from django.core.management.base import BaseCommand
from django.utils import timezone
from basic.services.notion_service import NotionSyncService
from datetime import datetime

class Command(BaseCommand):
    help = 'Sync strategy results (PolicyDetails) from Django DB to Notion'

    def add_arguments(self, parser):
        parser.add_argument(
            '--start-date',
            type=str,
            help='Sync records starting from this date (format: YYYY-MM-DD)',
        )
        parser.add_argument(
            '--policy-id',
            type=int,
            help='Sync a specific policy ID',
        )

    def handle(self, *args, **options):
        start_date_str = options.get('start_date')
        policy_id = options.get('policy_id')
        
        service = NotionSyncService()
        
        if policy_id:
            from basic.models import PolicyDetails
            try:
                policy = PolicyDetails.objects.get(id=policy_id)
                self.stdout.write(self.style.WARNING(f"Syncing policy: {policy}"))
                success = service.sync_policy_to_notion(policy)
                if success:
                    self.stdout.write(self.style.SUCCESS(f"Successfully synced policy {policy_id}"))
                else:
                    self.stdout.write(self.style.ERROR(f"Failed to sync policy {policy_id}"))
            except PolicyDetails.DoesNotExist:
                self.stdout.write(self.style.ERROR(f"Policy ID {policy_id} does not exist."))
            return

        start_date = None
        if start_date_str:
            try:
                start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
                self.stdout.write(self.style.WARNING(f"Filtering records from: {start_date}"))
            except ValueError:
                self.stdout.write(self.style.ERROR("Invalid date format. Use YYYY-MM-DD."))
                return

        self.stdout.write("Starting synchronization...")
        success, total = service.sync_all_policies(start_date=start_date)
        self.stdout.write(self.style.SUCCESS(f"Successfully synced {success} of {total} records to Notion."))
