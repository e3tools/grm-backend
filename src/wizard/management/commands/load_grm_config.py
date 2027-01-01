import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from wizard.config_loader import ConfigError, GrmConfigLoader


class Command(BaseCommand):
    help = (
        "Loads a grm-config.json file, made by the customization wizard of the GRM website, into the "
        "configuration tables and completes the first-run wizard."
    )

    def add_arguments(self, parser):
        parser.add_argument("file_path", help="Path to grm-config.json")
        parser.add_argument("--dry-run", action="store_true", help="Check the file and write nothing.")
        parser.add_argument(
            "--replace",
            action="store_true",
            help="Delete the current configuration first. Refused if there are issues, citizens or workers.",
        )
        parser.add_argument(
            "--country-level",
            help="Name of a level to add above the first one, for example Country. The system accepts only one "
            "top region, so this level is added by default when the file has more than one.",
        )

    def handle(self, *args, **options):
        try:
            with open(options["file_path"], encoding="utf-8-sig") as config_file:
                config = json.load(config_file)
        except OSError as error:
            raise CommandError(f"The file cannot be opened: {error}")
        except ValueError as error:
            raise CommandError(f"The file is not valid JSON: {error}")

        loader = GrmConfigLoader(config, country_level=options["country_level"])
        try:
            with transaction.atomic():
                loader.load(replace=options["replace"])
                if options["dry_run"]:
                    transaction.set_rollback(True)
        except ConfigError as error:
            raise CommandError("The configuration was not loaded.\n" + "\n".join(f"- {e}" for e in error.errors))

        for warning in loader.warnings:
            self.stdout.write(self.style.WARNING(f"Warning: {warning}"))
        for section, count in loader.counts.items():
            self.stdout.write(f"{section}: {count}")

        if options["dry_run"]:
            self.stdout.write(self.style.SUCCESS("The file is valid. Dry run: nothing was written."))
            return
        self.stdout.write(self.style.SUCCESS("Configuration loaded."))
        if loader.regions_pending:
            self.stdout.write(
                "The file has no regions. Log in as a grm_owner user, upload the Excel file of regions in "
                "step 3 of /wizard/ and finish the summary step. The dashboard stays closed until then."
            )
        self.stdout.write("Next: create the workers, and set the head of each department (appeals go to the head).")
