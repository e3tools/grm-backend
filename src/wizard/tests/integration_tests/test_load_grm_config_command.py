import json
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import CommandError, call_command
from django.urls import reverse

from authentication.factories import UserFactory
from dashboard.models import Project
from grm.tests.base import ViewTestCase
from issues.factories import IssueFactory
from issues.models import (
    AdministrativeLevel,
    AdministrativeRegion,
    CitizenAgeGroup,
    CitizenGroup,
    Component,
    IssueCategory,
    IssueDepartment,
    IssueStatus,
    IssueSubType,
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

FIXTURE = Path(__file__).parent.parent / "fixtures" / "grm-config.json"


class LoadGrmConfigCommandTest(ViewTestCase):
    """The fixture is the example of the GRM website (/schema/example.json), first format version."""

    def setUp(self):
        super().setUp()
        self.config = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def load(self, **options):
        out = StringIO()
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as config_file:
            json.dump(self.config, config_file)
            config_file.flush()
            call_command("load_grm_config", config_file.name, stdout=out, **options)
        return out.getvalue()

    def create_issue(self):
        category = IssueCategory.objects.get(abbreviation="ROAD")
        return IssueFactory(
            confirmed=True,
            status=IssueStatus.objects.get(initial_status=True),
            category=category,
            issue_sub_type=category.parent,
            issue_type=category.parent.parent,
            administrative_region=AdministrativeRegion.objects.get(name="Dima Village"),
        )

    def assert_refused(self, *messages, **options):
        with self.assertRaises(CommandError) as context:
            self.load(**options)
        for message in messages:
            self.assertIn(message, str(context.exception))

    def assert_nothing_loaded(self):
        for model in (AdministrativeLevel, AdministrativeRegion, IssueDepartment, IssueCategory, IssueStatus, Project):
            self.assertFalse(model.objects.exists(), model)
        self.assertFalse(WizardSection.wizard_setup_is_completed())

    def test_loads_every_section(self):
        self.load()

        project = Project.objects.get()
        self.assertEqual(project.name, "Rural Roads and Water Project")
        self.assertEqual(IssueDepartment.objects.count(), 4)
        self.assertEqual(IssueSubType.objects.count(), 5)
        self.assertEqual(IssueCategory.objects.count(), 5)
        self.assertEqual(CitizenAgeGroup.objects.count(), 4)
        self.assertEqual(CitizenGroup.objects.filter(type="citizen_group").count(), 3)
        self.assertEqual(CitizenGroup.objects.filter(type="citizen_group_2").count(), 2)
        self.assertEqual(Component.objects.count(), 2)
        self.assertEqual(SubComponent.objects.count(), 2)

    def test_category_routing(self):
        self.load()

        category = IssueCategory.objects.get(abbreviation="SEA")
        self.assertEqual(category.parent.name, "Conduct of staff")
        self.assertEqual(category.parent.parent.name, "Complaint")
        self.assertEqual(category.assigned_department.department.name, "Social Safeguards")
        self.assertEqual(category.assigned_appeal_department.department.name, "Project Coordination")
        self.assertEqual(category.assigned_escalation_department.department.name, "Social Safeguards")
        self.assertEqual(category.confidentiality_level, "anonymous")
        self.assertEqual(category.redirection_protocol, "department_head")

        # Works and Engineering has staff at Region and District: the lowest one is used.
        road = IssueCategory.objects.get(abbreviation="ROAD")
        self.assertEqual(road.assigned_department.administrative_level.name, "District")
        # No appeal department in the file: the same department.
        info = IssueCategory.objects.get(abbreviation="INFO")
        self.assertEqual(info.assigned_appeal_department, info.assigned_department)

    def test_each_status_flag_is_on_one_status(self):
        """In the fixture two statuses are open and two are final."""
        self.load()

        self.assertEqual(IssueStatus.objects.get(initial_status=True).name, "Open")
        self.assertEqual(IssueStatus.objects.get(open_status=True).name, "In progress")
        self.assertEqual(IssueStatus.objects.get(final_status=True).name, "Resolved")
        self.assertEqual(IssueStatus.objects.get(rejected_status=True).name, "Rejected")
        self.assertEqual(IssueStatus.objects.get(open_status=True).threshold_days_to_escalate, 15)

    def test_adds_country_level_above_several_top_regions(self):
        output = self.load()

        self.assertEqual(
            list(AdministrativeLevel.objects.values_list("name", flat=True)),
            ["Country", "Region", "District", "Village"],
        )
        root = AdministrativeRegion.objects.get(parent=None)
        self.assertEqual(root.name, self.config["project"]["country"])
        self.assertEqual(set(root.children.values_list("name", flat=True)), {"North Region", "South Region"})
        village = AdministrativeRegion.objects.get(name="Dima Village")
        self.assertEqual(village.hierarchical_name, f"Dima Village, Amara District, North Region, {root.name}")
        self.assertIn('added the level "Country"', output)

    def test_keeps_levels_when_there_is_one_top_region(self):
        self.config["administrative_levels"].insert(0, {"name": "Nation"})
        for region in self.config["administrative_regions"]:
            region["parent"] = region["parent"] or "Sanara"
        # The order of the rows does not matter.
        self.config["administrative_regions"].append({"name": "Sanara", "level": "Nation", "parent": None})

        self.load()

        self.assertEqual(AdministrativeLevel.objects.first().name, "Nation")
        self.assertEqual(AdministrativeLevel.objects.count(), 4)
        self.assertEqual(AdministrativeRegion.objects.get(parent=None).name, "Sanara")

    def test_dashboard_opens_after_loading(self):
        owner = UserFactory(grm_owner=True)
        self.assertRedirects(
            self.get(reverse("dashboard:diagnostics:home"), user=owner),
            reverse("wizard:customization_wizard"),
            fetch_redirect_response=False,
        )

        self.load()

        self.assertTrue(WizardSection.wizard_setup_is_completed())
        self.assertEqual(self.get(reverse("dashboard:diagnostics:home"), user=owner).status_code, 200)

    def test_a_case_can_be_accepted_and_resolved(self):
        self.load()
        issue = self.create_issue()
        manager = UserFactory(grm_manager=True)

        for url_name, data, status in (
            ("submit_issue_open_status", {}, "In progress"),
            ("submit_issue_research_result", {"research_result": "Repaired."}, "Resolved"),
        ):
            url = reverse(f"dashboard:grm:{url_name}", kwargs={"issue": issue.id})
            self.assertEqual(self.post(url, data=data, ajax=True, user=manager).status_code, 200)
            issue.refresh_from_db()
            self.assertEqual(issue.status.name, status)

    def test_without_regions_the_wizard_stays_at_the_regions_step(self):
        self.config["administrative_regions"] = []

        output = self.load()

        self.assertIn("step 3", output)
        statuses = dict(WizardSection.objects.values_list("name", "status"))
        self.assertEqual(statuses.pop(ADMINISTRATIVE_REGIONS_CHOICE), IN_PROGRESS_CHOICE)
        self.assertEqual(statuses.pop(SUMMARY_CHOICE), NOT_STARTED_CHOICE)
        self.assertEqual(set(statuses.values()), {COMPLETED_CHOICE})
        self.assertEqual(AdministrativeLevel.objects.first().name, "Country")

    def test_same_name_in_different_places(self):
        self.config["administrative_regions"] += [
            {"name": "Eto Village", "level": "Village", "parent": "Belo District"},
        ]
        self.load()
        self.assertEqual(AdministrativeRegion.objects.filter(name="Eto Village").count(), 2)

    def test_reports_all_problems_and_writes_nothing(self):
        self.config["categories"][0]["department"] = "Nobody"
        self.config["categories"][1]["sub_type"] = "Nothing"
        self.config["categories"][2]["confidentiality_level"] = "secret"
        self.config["administrative_regions"][2]["parent"] = "Nowhere"
        self.config["departments"][0]["administrative_levels"] = ["Planet"]

        self.assert_refused('"Nobody"', '"Nothing"', "confidentiality_level", '"Nowhere"', '"Planet"')
        self.assert_nothing_loaded()

    def test_refuses_statuses_without_one_of_each_role(self):
        self.config["statuses"].append({"name": "Under review", "threshold_days": 2, "open": True})
        self.assert_refused('must be open. Found: "In progress", "Under review"')
        self.assert_nothing_loaded()

    def test_refuses_other_format_version(self):
        self.config["schema_version"] = "2.0"
        self.assert_refused("2.0")

    def test_refuses_missing_or_invalid_file(self):
        with self.assertRaisesMessage(CommandError, "cannot be opened"):
            call_command("load_grm_config", "/does/not/exist.json")
        with self.assertRaisesMessage(CommandError, "not valid JSON"):
            call_command("load_grm_config", __file__)

    def test_dry_run_writes_nothing(self):
        self.assertIn("nothing was written", self.load(dry_run=True))
        self.assert_nothing_loaded()

    def test_second_load_needs_replace(self):
        self.load()
        self.assert_refused("--replace")

        self.config["departments"].append({"name": "Finance", "administrative_levels": ["Region"]})
        self.load(replace=True)
        self.assertEqual(IssueDepartment.objects.count(), 5)
        self.assertEqual(Project.objects.count(), 1)

    def test_replace_is_refused_when_there_are_issues(self):
        self.load()
        issue = self.create_issue()
        self.assert_refused("cannot be replaced", replace=True)
        issue.refresh_from_db()
        self.assertTrue(IssueCategory.objects.filter(abbreviation="ROAD").exists())
