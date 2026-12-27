from concurrent.futures import ThreadPoolExecutor
from threading import Event

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, transaction
from django.http import Http404
from django.test import skipUnlessDBFeature
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depot.models import DepotItem, DepotRecord, MaintenancePlan
from ephios_depot.views.control import ControlDeviationView, ControlSummaryView, ControlView
from ephios_depot.views.maintenance import MaintenanceSettingsView
from ephios_deviations.models import Deviation, DeviationAttachment, DeviationComment, DeviationType
from ephios_depot.models import Equipment
from ephios_vehicles.models import Vehicle, VehicleBooking
from tests.conftest import ConcurrencyTestCase
from tests.conftest import MAINTENANCE, scheduled, set_schedule


@skipUnlessDBFeature("has_select_for_update")
class RunConcurrencyTests(ConcurrencyTestCase):
    def complete(self, user, run):
        piece = run.answered([Equipment.objects.get(pk=self.equipment.pk)])[0]
        run.results = {str(piece.pk): str(piece.expected)}
        run.save(update_fields=["results"])
        request = self.request(user, "depot:control_summary", run.pk)
        return ControlSummaryView.as_view()(request, pk=run.pk)

    def test_maintenance_settings_read_the_stock_row_after_acquiring_its_lock(self):
        set_schedule(self.equipment, enabled=True)
        plan = scheduled(self.equipment)
        waiting = Event()

        def save_settings():
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and MaintenancePlan._meta.db_table in sql:
                    waiting.set()
                return execute(sql, params, many, context)

            try:
                request = self.request(
                    self.user,
                    "depot:maintenance_settings",
                    plan.pk,
                    **MAINTENANCE,
                )
                with connection.execute_wrapper(observe):
                    return MaintenanceSettingsView.as_view()(request, pk=plan.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                MaintenancePlan.objects.select_for_update().get(pk=plan.pk)
                result = executor.submit(save_settings)
                self.assertTrue(waiting.wait(timeout=10))
                Equipment.objects.filter(pk=self.equipment.pk).update(amount=7)
            response = result.result(timeout=10)
        self.assertEqual(response.status_code, 302, response.content)
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, 7)
        self.assertEqual(str(scheduled(self.equipment).maintenance_repeats), "RRULE:FREQ=WEEKLY")

    def test_two_check_ins_of_one_drive_put_the_stock_back_once(self):
        drive = VehicleBooking.objects.start(
            self.user, Vehicle.objects.create(name="Returning vehicle"), purpose="Training"
        )
        DepotRecord.objects.set_packed(drive, [self.equipment.pk])
        drive.end()
        item = DepotItem.objects.get(record__drive_id=drive.pk)

        def check_in():
            try:
                item.bring_back(self.user)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(check_in), executor.submit(check_in)]
            for future in futures:
                future.result(timeout=10)
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, 2)
        self.assertEqual(self.equipment.history.filter(quantity_delta=1).count(), 1)
        self.assertFalse(DepotItem.objects.out().filter(record__drive_id=drive.pk).exists())
        self.assertIsNotNone(DepotRecord.objects.get(drive_id=drive.pk).completed_at)

    def test_a_technician_who_may_change_equipment_saves_settings_and_completes_a_control(self):
        technician = UserProfile.objects.create(
            email="scoped-technician@example.test", display_name="Scoped"
        )
        assign_perm("depot.manage_equipment", technician)
        for permission in ("depot.view_equipment", "depot.change_equipment"):
            assign_perm(permission, technician)
        set_schedule(self.equipment, enabled=True)
        plan = scheduled(self.equipment)
        request = self.request(
            technician,
            "depot:maintenance_settings",
            plan.pk,
            **MAINTENANCE,
        )
        self.assertEqual(
            MaintenanceSettingsView.as_view()(request, pk=plan.pk).status_code,
            302,
        )
        run = DepotRecord.objects.create(user=technician)
        DepotItem.objects.create(record=run, equipment=self.equipment)
        self.assertEqual(self.complete(technician, run).status_code, 302)
        run.refresh_from_db()
        self.equipment.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(
            (self.equipment.amount, str(scheduled(self.equipment).maintenance_repeats)),
            (2, "RRULE:FREQ=WEEKLY"),
        )

    def test_a_waiting_answer_cannot_overwrite_a_completed_control_snapshot(self):
        run = DepotRecord.objects.create(user=self.user)
        DepotItem.objects.create(record=run, equipment=self.equipment)
        waiting = Event()

        def answer():
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and DepotRecord._meta.db_table in sql:
                    waiting.set()
                return execute(sql, params, many, context)

            try:
                request = self.request(self.user, "depot:control", run.pk, ok=[self.equipment.pk])
                with connection.execute_wrapper(observe):
                    return ControlView.as_view()(request, pk=run.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                DepotRecord.objects.select_for_update().get(pk=run.pk)
                result = executor.submit(answer)
                self.assertTrue(waiting.wait(timeout=10))
                self.assertEqual(self.complete(self.user, run).status_code, 302)
                run.refresh_from_db()
                recorded = run.results
            with self.assertRaises(Http404):
                result.result(timeout=10)
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(run.results, recorded)

    def test_two_saves_of_one_item_create_one_pending_deviation(self):
        run = DepotRecord.objects.create(user=self.user)
        DepotItem.objects.create(record=run, equipment=self.equipment)
        deviation_type = DeviationType.objects.create(title="Equipment")
        waiting = [Event(), Event()]

        def save(position):
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and DepotRecord._meta.db_table in sql:
                    waiting[position].set()
                return execute(sql, params, many, context)

            try:
                request = self.request(
                    self.user,
                    "depot:control_deviation",
                    run.pk,
                    self.equipment.pk,
                    title="Broken radio",
                    type=deviation_type.pk,
                    description=f"Saved in tab {position}",
                    priority=Deviation.Priorities.NORMAL,
                )
                with connection.execute_wrapper(observe):
                    return ControlDeviationView.as_view()(
                        request, pk=run.pk, equipment=self.equipment.pk
                    )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            with transaction.atomic():
                DepotRecord.objects.select_for_update().get(pk=run.pk)
                results = [executor.submit(save, position) for position in range(2)]
                for waiter in waiting:
                    self.assertTrue(waiter.wait(timeout=10))
            for result in results:
                self.assertEqual(result.result(timeout=10).status_code, 302)
        deviation = run.linked_deviations().get()
        self.assertEqual(deviation.subject, self.equipment)
        self.assertEqual(deviation.type, deviation_type)
        self.assertEqual(deviation.status, Deviation.Statuses.DRAFT)
        self.assertIn(deviation.description, ["Saved in tab 0", "Saved in tab 1"])
        self.assertFalse(Deviation.objects.viewable_by(self.user).filter(pk=deviation.pk).exists())

    def test_a_waiting_deletion_cannot_remove_a_deviation_published_by_completion(self):
        run = DepotRecord.objects.create(user=self.user)
        DepotItem.objects.create(record=run, equipment=self.equipment)
        deviation = Deviation.objects.create(
            title="Broken radio",
            description="Cracked casing",
            status=Deviation.Statuses.DRAFT,
            subject=self.equipment,
            submitter=self.user,
            submitter_email=self.user.email,
        )
        run.link_deviation(deviation, equipment=self.equipment)
        comment = DeviationComment.objects.create(deviation=deviation, user=self.user)
        attachment = DeviationAttachment.create_from_upload(
            comment, self.user, SimpleUploadedFile("casing.txt", b"photo")
        )
        waiting = Event()

        def delete():
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and DepotRecord._meta.db_table in sql:
                    waiting.set()
                return execute(sql, params, many, context)

            try:
                request = self.request(
                    self.user,
                    "depot:control_deviation",
                    run.pk,
                    self.equipment.pk,
                    remove="1",
                )
                with connection.execute_wrapper(observe):
                    return ControlDeviationView.as_view()(
                        request, pk=run.pk, equipment=self.equipment.pk
                    )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                DepotRecord.objects.select_for_update().get(pk=run.pk)
                result = executor.submit(delete)
                self.assertTrue(waiting.wait(timeout=10))
                self.assertEqual(self.complete(self.user, run).status_code, 302)
            with self.assertRaises(Http404):
                result.result(timeout=10)
        run.refresh_from_db()
        deviation.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(deviation.status, Deviation.Statuses.REPORTED)
        self.assertEqual(list(run.linked_deviations()), [deviation])
        self.assertEqual(comment.attachments.get(), attachment)
        self.assertTrue(attachment.file.storage.exists(attachment.file.name))
