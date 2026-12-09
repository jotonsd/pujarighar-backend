"""Restore ProductVariant.legacy_uuid from a pg_dump taken BEFORE migration
0148 (UUID -> bigint), so variant QR stickers printed before it
(`PG-VARIANT:<uuid>`) scan again.

0148 numbered variants with
    ROW_NUMBER() OVER (ORDER BY created_at, id)
over the old UUID ids, so the Nth old variant in that order is new id N.
Each pairing is double-checked against created_at, which the migration
carried over unchanged; any mismatch is reported and skipped.

    python manage.py backfill_variant_legacy_uuid path/to/pre_migration.dump [--dry-run]
"""
import shutil
import subprocess
from datetime import datetime
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from api.models import ProductVariant


class Command(BaseCommand):
    help = "Fill ProductVariant.legacy_uuid from a pre-bigint-migration pg_dump."

    def add_arguments(self, parser):
        parser.add_argument('dump', help='pg_dump custom-format file taken before migration 0148')
        parser.add_argument('--dry-run', action='store_true', help='Report the mapping without saving')

    def handle(self, dump, dry_run, **opts):
        if not shutil.which('pg_restore'):
            raise CommandError('pg_restore not found on PATH')
        proc = subprocess.run(
            ['pg_restore', '-a', '-t', 'api_productvariant', '-f', '-', dump],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise CommandError(proc.stderr.strip() or 'pg_restore failed')

        rows, columns, in_copy = [], None, False
        for line in proc.stdout.splitlines():
            if line.startswith('COPY public.api_productvariant'):
                columns = [c.strip() for c in line[line.index('(') + 1:line.index(')')].split(',')]
                in_copy = True
                continue
            if in_copy:
                if line == '\\.':
                    break
                rows.append(dict(zip(columns, line.split('\t'))))
        if columns is None:
            raise CommandError('No api_productvariant data found in the dump')
        try:
            old = [(datetime.fromisoformat(r['created_at']), UUID(r['id'])) for r in rows]
        except ValueError:
            raise CommandError('Variant ids in this dump are not UUIDs — was it taken after migration 0148?')

        # Same ordering 0148 used. Postgres orders uuid by its bytes, which
        # is the same as ordering Python UUIDs.
        old.sort()
        current = {v.id: v for v in ProductVariant.objects.all()}

        matched, skipped = [], []
        for new_id, (created_at, old_uuid) in enumerate(old, start=1):
            variant = current.get(new_id)
            if variant is None:
                skipped.append((old_uuid, new_id, 'variant no longer exists'))
            elif variant.created_at != created_at:
                skipped.append((old_uuid, new_id, f'created_at mismatch ({variant.created_at} != {created_at})'))
            elif variant.legacy_uuid not in (None, old_uuid):
                skipped.append((old_uuid, new_id, f'already has legacy_uuid {variant.legacy_uuid}'))
            else:
                matched.append((variant, old_uuid))

        for old_uuid, new_id, reason in skipped:
            self.stdout.write(self.style.WARNING(f'SKIP {old_uuid} -> id {new_id}: {reason}'))

        if not dry_run:
            with transaction.atomic():
                for variant, old_uuid in matched:
                    variant.legacy_uuid = old_uuid
                    variant.save(update_fields=['legacy_uuid'])

        verb = 'Would map' if dry_run else 'Mapped'
        self.stdout.write(self.style.SUCCESS(f'{verb} {len(matched)} variant(s); skipped {len(skipped)}.'))
