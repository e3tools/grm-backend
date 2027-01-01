"""
Loads a `grm-config.json` file (made by the customization wizard of the GRM website) into the
configuration tables, and marks the matching sections of the first-run wizard as completed.

Entries of the file are linked by name. The format is described in docs/configuration-wizard.md.
"""

from __future__ import annotations

from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction

from authentication.models import Facilitator, GovernmentWorker
from dashboard.models import Project
from grm.constants import FEWER_ISSUES_CHOICE, LOW_CHOICE
from issues.models import (
    AdministrativeLevel,
    AdministrativeRegion,
    Citizen,
    CitizenAgeGroup,
    CitizenGroup,
    Component,
    Issue,
    IssueCategory,
    IssueDepartment,
    IssueDepartmentAdministrativeLevel,
    IssueStatus,
    IssueSubType,
    IssueType,
    SubComponent,
)
from wizard.constants import (
    ADMINISTRATIVE_REGIONS_CHOICE,
    COMPLETED_CHOICE,
    IN_PROGRESS_CHOICE,
    NOT_STARTED_CHOICE,
    SUMMARY_CHOICE,
)
from wizard.models import WizardSection

SUPPORTED_MAJOR_VERSION = "1"

# Names that mean "the whole country", so the first level needs no extra level above it.
COUNTRY_LEVEL_NAMES = {"country", "national", "nation", "pays", "país", "pais", "nacional"}

LIST_SECTIONS = (
    "administrative_levels",
    "administrative_regions",
    "departments",
    "issue_types",
    "categories",
    "statuses",
    "citizen_age_groups",
    "citizen_groups",
    "components",
)
REQUIRED_SECTIONS = ("administrative_levels", "departments", "issue_types", "categories", "statuses")

# Deleted in this order by `replace`: children before parents.
CONFIG_MODELS = (
    IssueCategory,
    IssueSubType,
    IssueType,
    IssueDepartmentAdministrativeLevel,
    IssueDepartment,
    AdministrativeRegion,
    AdministrativeLevel,
    IssueStatus,
    CitizenAgeGroup,
    CitizenGroup,
    SubComponent,
    Component,
)
# Rows that point at the configuration. Replacing it would delete them by cascade.
DEPENDENT_MODELS = (Issue, Citizen, GovernmentWorker, Facilitator)


class ConfigError(Exception):
    """The file cannot be loaded. `errors` has one message per problem."""

    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("\n".join(self.errors))


class GrmConfigLoader:
    def __init__(self, config, country_level=None):
        self.config = config
        self.country_level = (country_level or "").strip()
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.counts: dict[str, int] = {}

    # ---- public -----------------------------------------------------------------------------

    def load(self, replace=False):
        """Checks the file and writes it in one transaction. Raises ConfigError, writing nothing."""
        self._check()
        if self.errors:
            raise ConfigError(self.errors)

        with transaction.atomic():
            self._prepare_tables(replace)
            self._load_project()
            levels = self._load_levels()
            self._load_regions(levels)
            department_levels = self._load_departments(levels)
            sub_types = self._load_issue_types()
            self._load_categories(department_levels, sub_types)
            self._load_statuses()
            self._load_citizen_groups()
            self._load_components()
            if self.errors:
                raise ConfigError(self.errors)
            self._update_wizard_sections()

    @property
    def regions_pending(self):
        return not self.config["administrative_regions"]

    # ---- checks -----------------------------------------------------------------------------

    def _check(self):
        config = self.config
        if not isinstance(config, dict):
            raise ConfigError("The file must contain one JSON object.")

        version = str(config.get("schema_version", ""))
        if version.split(".")[0] != SUPPORTED_MAJOR_VERSION:
            raise ConfigError(
                f'schema_version is "{version}". This command reads version {SUPPORTED_MAJOR_VERSION}.x files.'
            )

        self.config = config = {**config}
        if not isinstance(config.get("project"), dict):
            config["project"] = {}
        for section in LIST_SECTIONS:
            rows = config.setdefault(section, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ConfigError(f"{section}: must be a list of objects.")
            for position, row in enumerate(rows, start=1):
                if not self._text(row, "name"):
                    self.errors.append(f"{section}: entry {position} has no name.")
        if self.errors:
            return

        if not self._text(config["project"], "name"):
            self.errors.append("project: the name is missing.")
        for section in REQUIRED_SECTIONS:
            if not config[section]:
                self.errors.append(f"{section}: at least one entry is needed.")
        for section in LIST_SECTIONS:
            if section != "administrative_regions":  # two villages can have the same name
                self._check_unique(section, [self._text(row, "name") for row in config[section]])

        self._check_statuses()

    def _check_unique(self, section, names):
        seen = set()
        for name in names:
            if name in seen:
                self.errors.append(f'{section}: "{name}" appears more than once.')
            seen.add(name)

    def _check_statuses(self):
        """
        The dashboard reads each status with `IssueStatus.objects.get(<flag>=True)`, so each flag must
        be on exactly one row. Files from the first version of the website wizard can mark the first
        step also as open, and the rejected step also as final; the first flag wins there.
        """
        self.status_roles = {}
        by_role = defaultdict(list)
        for row in self.config["statuses"]:
            if row.get("rejected"):
                role = "rejected"
            elif row.get("initial"):
                role = "initial"
            elif row.get("final"):
                role = "final"
            elif row.get("open"):
                role = "open"
            else:
                role = None
                self.warnings.append(
                    f'statuses: "{row["name"]}" is not the initial, open, final or rejected status. '
                    "It is loaded, but no dashboard button moves a case to it."
                )
            self.status_roles[self._text(row, "name")] = role
            if role:
                by_role[role].append(self._text(row, "name"))

        if self.config["statuses"]:
            for role in ("initial", "open", "final", "rejected"):
                names = by_role[role]
                if len(names) != 1:
                    found = ", ".join(f'"{name}"' for name in names) or "none"
                    self.errors.append(f"statuses: exactly one status must be {role}. Found: {found}.")

    # ---- writing ----------------------------------------------------------------------------

    def _prepare_tables(self, replace):
        used = [model for model in CONFIG_MODELS if model.objects.exists()]
        if not used:
            return
        if not replace:
            names = ", ".join(str(model._meta.verbose_name_plural) for model in used)
            raise ConfigError(
                f"The database already has configuration data ({names}). Nothing was changed. "
                "Use --replace to delete it and load the file."
            )
        dependents = [model for model in DEPENDENT_MODELS if model.objects.exists()]
        if dependents:
            names = ", ".join(str(model._meta.verbose_name_plural) for model in dependents)
            raise ConfigError(
                f"The configuration cannot be replaced: the database has data that depends on it ({names}). "
                "Nothing was changed. Edit the configuration in the Django admin."
            )
        for model in CONFIG_MODELS:
            model.objects.all().delete()

    def _load_project(self):
        project = Project.objects.first() or Project()
        project.name = self._text(self.config["project"], "name")
        project.description = self._text(self.config["project"], "description")
        self._save("project", project)

    def _load_levels(self):
        """Creates the levels from top to bottom: the rest of the code orders them by id."""
        names = [self._text(row, "name") for row in self.config["administrative_levels"]]
        self.root_level_name = self._country_level_to_add(names)
        if self.root_level_name:
            if self.root_level_name in names:
                raise ConfigError(
                    f'administrative_levels: a level above "{names[0]}" is needed, because the system accepts only '
                    f'one top region, but the name "{self.root_level_name}" is already used. '
                    "Choose another name with --country-level."
                )
            names.insert(0, self.root_level_name)

        levels = {}
        for name in names:
            level = AdministrativeLevel(name=name)
            if self._save("administrative_levels", level):
                levels[name] = level
        self.level_order = {name: position for position, name in enumerate(names)}
        return levels

    def _country_level_to_add(self, names):
        """`AdministrativeRegion` allows one row with no parent. Says which level to add on top, if any."""
        if self.country_level:
            return self.country_level

        regions = self.config["administrative_regions"]
        if regions:
            needed = sum(1 for row in regions if not self._text(row, "parent")) > 1
        else:
            needed = names[0].lower() not in COUNTRY_LEVEL_NAMES
        if not needed:
            return ""

        languages = self.config["project"].get("languages") or ["en"]
        name = "Pays" if str(languages[0]).lower().startswith("fr") else "Country"
        self.warnings.append(
            f'administrative_levels: added the level "{name}" above "{names[0]}", because the system accepts '
            "only one top region. Choose another name with --country-level."
        )
        return name

    def _load_regions(self, levels):
        rows = self.config["administrative_regions"]
        root = None
        if self.root_level_name and rows:
            project = self.config["project"]
            root_name = self._text(project, "country") or self._text(project, "name")
            root = AdministrativeRegion(
                name=root_name, administrative_level=levels[self.root_level_name], hierarchical_name=root_name
            )
            if not self._save("administrative_regions", root):
                return

        rows_by_level = defaultdict(list)
        for row in rows:
            level = self._text(row, "level")
            if level in levels:
                rows_by_level[level].append(row)
            else:
                self.errors.append(
                    f'administrative_regions: "{row["name"]}" uses the level "{level}", which does not exist.'
                )

        # A country can have thousands of regions, so each level is saved with one query.
        created = defaultdict(list)  # name -> regions of the levels above
        first_level = self._text(self.config["administrative_levels"][0], "name")
        for level in sorted(rows_by_level, key=self.level_order.get):
            batch = {}
            for row in rows_by_level[level]:
                name, parent_name = self._text(row, "name"), self._text(row, "parent")
                parent = root
                if parent_name:
                    parents = created[parent_name]
                    if len(parents) != 1:
                        problem = "is not in a level above" if not parents else "is the name of more than one region"
                        self.errors.append(f'administrative_regions: "{name}": the parent "{parent_name}" {problem}.')
                        continue
                    parent = parents[0]
                elif level != first_level:
                    self.errors.append(f'administrative_regions: "{name}" ({level}) has no parent.')
                    continue

                region = AdministrativeRegion(name=name, administrative_level=levels[level], parent=parent)
                region.hierarchical_name = f"{name}, {parent.hierarchical_name}" if parent else name
                key = (name, parent.pk if parent else None)
                if key in batch:
                    self.errors.append(f'administrative_regions: "{region.hierarchical_name}" appears more than once.')
                elif len(name) > AdministrativeRegion._meta.get_field("name").max_length:
                    self.errors.append(f'administrative_regions: the name "{name[:40]}…" is too long.')
                else:
                    batch[key] = region
            AdministrativeRegion.objects.bulk_create(batch.values(), batch_size=1000)
            for region in batch.values():
                created[region.name].append(region)
            self._count("administrative_regions", len(batch))

    def _load_departments(self, levels):
        """
        Returns {department name: link to use in categories}. A category points at a department *at a level*,
        but assignment and escalation read only the department. The lowest level is used: cases start there.
        """
        lowest = max(levels, key=self.level_order.get) if levels else None
        result = {}
        for row in self.config["departments"]:
            name = self._text(row, "name")
            department = IssueDepartment(name=name)
            if not self._save("departments", department):
                continue
            names = list(dict.fromkeys(row.get("administrative_levels") or []))
            for level in [level for level in names if level not in levels]:
                self.errors.append(f'departments: "{name}" uses the level "{level}", which does not exist.')
            names = sorted((level for level in names if level in levels), key=self.level_order.get)
            if not names and lowest:
                self.warnings.append(f'departments: "{name}" has no administrative level. "{lowest}" is used.')
                names = [lowest]
            for level in names:
                result[name] = IssueDepartmentAdministrativeLevel.objects.create(
                    department=department, administrative_level=levels[level]
                )
        return result

    def _load_issue_types(self):
        sub_types = {}
        for row in self.config["issue_types"]:
            issue_type = IssueType(name=self._text(row, "name"))
            if not self._save("issue_types", issue_type):
                continue
            for name in row.get("sub_types") or []:
                sub_type = IssueSubType(name=str(name).strip(), parent=issue_type)
                if self._save("issue_sub_types", sub_type):
                    sub_types[(issue_type.name, sub_type.name)] = sub_type
        return sub_types

    def _load_categories(self, department_levels, sub_types):
        for row in self.config["categories"]:
            name = self._text(row, "name")
            department = self._text(row, "department")
            targets = {}
            for key in ("department", "appeal_department", "escalation_department"):
                target = self._text(row, key) or department
                targets[key] = department_levels.get(target)
                if not targets[key]:
                    label = key.replace("_", " ")
                    self.errors.append(f'categories: "{name}": the {label} "{target}" does not exist.')

            issue_type, sub_type = self._text(row, "issue_type"), self._text(row, "sub_type")
            parent = sub_types.get((issue_type, sub_type))
            if sub_type and not parent:
                self.errors.append(f'categories: "{name}": the type "{issue_type}" has no sub-type "{sub_type}".')
            elif not sub_type:
                self.warnings.append(f'categories: "{name}" has no sub-type, so the forms do not offer it.')
            abbreviation = self._text(row, "abbreviation")
            if not abbreviation:
                self.warnings.append(f'categories: "{name}" has no abbreviation. It is the start of the case code.')
            if not all(targets.values()):
                continue

            self._save(
                "categories",
                IssueCategory(
                    name=name,
                    abbreviation=abbreviation,
                    assigned_department=targets["department"],
                    assigned_appeal_department=targets["appeal_department"],
                    assigned_escalation_department=targets["escalation_department"],
                    parent=parent,
                    confidentiality_level=self._text(row, "confidentiality_level") or LOW_CHOICE,
                    redirection_protocol=self._text(row, "redirection_protocol") or FEWER_ISSUES_CHOICE,
                ),
            )

    def _load_statuses(self):
        for row in self.config["statuses"]:
            role = self.status_roles[self._text(row, "name")]
            closed = role in ("final", "rejected")
            self._save(
                "statuses",
                IssueStatus(
                    name=self._text(row, "name"),
                    # The first-run wizard has no deadlines for closed cases either.
                    threshold_days=1 if closed else row.get("threshold_days") or 1,
                    threshold_days_to_escalate=None if closed else row.get("threshold_days_to_escalate"),
                    initial_status=role == "initial",
                    open_status=role == "open",
                    final_status=role == "final",
                    rejected_status=role == "rejected",
                ),
            )

    def _load_citizen_groups(self):
        for row in self.config["citizen_age_groups"]:
            self._save("citizen_age_groups", CitizenAgeGroup(name=self._text(row, "name")))
        for row in self.config["citizen_groups"]:
            self._save("citizen_groups", CitizenGroup(name=self._text(row, "name"), type=self._text(row, "type")))

    def _load_components(self):
        for row in self.config["components"]:
            name = self._text(row, "name")
            # The description is required in the database; the name is better than an empty text.
            component = Component(name=name, description=self._text(row, "description") or name)
            if not self._save("components", component):
                continue
            for sub_row in row.get("sub_components") or []:
                sub_name = self._text(sub_row, "name")
                description = self._text(sub_row, "description") or sub_name
                self._save("sub_components", SubComponent(name=sub_name, description=description, parent=component))

    def _update_wizard_sections(self):
        """
        Marks the wizard as completed. Without regions, it stays open at the regions step, where the
        owner uploads the Excel file, and at the summary, where the setup is finished.
        """
        WizardSection.objects.update(status=COMPLETED_CHOICE)
        if self.regions_pending:
            WizardSection.objects.filter(name=ADMINISTRATIVE_REGIONS_CHOICE).update(status=IN_PROGRESS_CHOICE)
            WizardSection.objects.filter(name=SUMMARY_CHOICE).update(status=NOT_STARTED_CHOICE)

    # ---- helpers ----------------------------------------------------------------------------

    @staticmethod
    def _text(row, key):
        value = row.get(key)
        return "" if value is None else str(value).strip()

    def _count(self, section, number=1):
        self.counts[section] = self.counts.get(section, 0) + number

    def _save(self, section, instance):
        """Validates and saves one row. Collects the problems, so that all are reported together."""
        try:
            instance.full_clean()
        except ValidationError as error:
            for field, messages in error.message_dict.items():
                for message in messages:
                    self.errors.append(f'{section}: "{instance.name}": {field}: {message}')
            return False
        instance.save()
        self._count(section)
        return True
