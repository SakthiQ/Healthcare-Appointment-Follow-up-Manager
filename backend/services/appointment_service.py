from contextlib import contextmanager
from typing import List, Optional, Tuple
from datetime import datetime, timezone
import logging
import threading
from sqlalchemy import inspect
from sqlalchemy.orm import Session
from app.exceptions import NotFoundError, ConflictError, ValidationError, ForbiddenError
from app.core.datetime_utils import ensure_utc
from models.user import User, UserRole
from models.appointment import Appointment, AppointmentStatus
from models.notification import NotificationType
from repositories.appointment_repository import appointment_repository
from repositories.doctor_repository import doctor_repository
from repositories.hold_repository import hold_repository
from services.slot_service import slot_service
from services.hold_service import hold_service
from services.notification_service import notification_service
from services.reminder_service import reminder_service
from services.calendar_service import calendar_service
from services.waitlist_service import local_date, waitlist_service
from schemas.appointment import (
    AppointmentCreateRequest,
    AppointmentRescheduleRequest,
    AppointmentCancelRequest,
    AppointmentResponse
)

logger = logging.getLogger(__name__)

# Application-level lock for SQLite only (tests, local development), which has no row
# locks. On PostgreSQL bookings are serialised per doctor by the doctor-row lock
# (SELECT ... FOR UPDATE) and the exclusion constraint has the final say, so a
# process-wide lock there would only make every booking for every doctor queue behind
# one another.
_booking_lock = threading.Lock()


@contextmanager
def _sqlite_booking_lock(db: Session):
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        with _booking_lock:
            yield
    else:
        yield


def _abandon_failed_side_effect(db: Session, appt: Appointment, description: str) -> None:
    """Call from the except block of a post-commit side effect. A failed flush
    leaves the session unusable until rollback, which would turn the side
    effect's failure into a failed request for a change that already committed.
    Rollback also expires `appt`, so its id is read from the identity map, which
    needs no database round trip."""
    appointment_id = inspect(appt).identity[0]
    db.rollback()
    logger.exception("Failed to %s for appointment %s", description, appointment_id)


class AppointmentService:
    def create_appointment(
        self, db: Session, patient_id: str, req: AppointmentCreateRequest
    ) -> AppointmentResponse:
        """Transactionally create/confirm an appointment. Database is the final authority."""
        # 1. Option A: Create from active Hold
        if req.hold_id:
            # Validate hold confirmation under lock/validation
            hold = hold_service.confirm_hold(db, req.hold_id, patient_id=patient_id)
            doctor_profile_id = hold.doctor_id
            start_time = ensure_utc(hold.start_time)
            end_time = ensure_utc(hold.end_time)

            # Lock order everywhere: doctor row, then appointment rows. Held until
            # the commit below, so a concurrent leave creation cannot slip in
            # between the schedule check and the insert.
            doctor = doctor_repository.get_by_id(db, doctor_profile_id, with_for_update=True)
            if not doctor:
                raise NotFoundError("Doctor profile not found.")

            # The schedule may have changed since the hold was taken: an admin
            # can add leave or deactivate the doctor while a hold is active.
            if not slot_service.validate_slot_boundary(db, doctor_profile_id, start_time, end_time):
                raise ConflictError("This slot is no longer available. Please select another slot.")

            # On SQLite, the same app-level lock as the direct-booking path
            # serialises the critical section (overlap check -> hold deactivation
            # -> appointment insert). On PostgreSQL the doctor-row lock taken
            # above already does, per doctor. The database constraints remain the
            # final authority either way.
            with _sqlite_booking_lock(db):
                # Transactional overlap check under for_update
                overlapping = appointment_repository.get_active_overlapping(
                    db, doctor_profile_id, start_time, end_time, with_for_update=True
                )
                if overlapping:
                    raise ConflictError("Slot has already been booked by another user.")

                # Release the hold and insert the appointment in ONE transaction:
                # the hold is only flushed here and is committed by the
                # appointment insert below. If that insert loses a race (409) the
                # rollback also restores the hold, so the patient keeps it
                # instead of ending up with neither a hold nor an appointment.
                hold_repository.deactivate_no_commit(db, hold)

                # Create the confirmed appointment and its notification jobs, then commit
                # the hold release, the insert and the jobs together.
                appt = appointment_repository.create_no_commit(
                    db=db,
                    patient_id=patient_id,
                    doctor_user_id=doctor.user_id,
                    doctor_profile_id=doctor.id,
                    start_time=start_time,
                    end_time=end_time,
                    status=AppointmentStatus.CONFIRMED,
                    notes=req.notes,
                )
                self._stage_booking_notifications(db, appt)
                appointment_repository.commit_booking(db, appt)
            response = AppointmentResponse.model_validate(appt)
            self._safe_sync_calendar(db, appt, "created")
            return response

        # 2. Option B: Direct slot booking
        if not req.start_time or not req.end_time:
            raise ValidationError("Either hold_id or start_time and end_time must be provided.")

        doctor_profile_id = req.doctor_id
        start_time = ensure_utc(req.start_time)
        end_time = ensure_utc(req.end_time)

        now = datetime.now(timezone.utc)
        if start_time <= now:
            raise ValidationError("Cannot book an appointment in the past.")

        # Doctor row first, held until the commit below (see the hold path above).
        doctor = doctor_repository.get_by_id(db, doctor_profile_id, with_for_update=True)
        if not doctor:
            raise NotFoundError("Doctor profile not found.")

        # Validate slot boundaries
        is_valid = slot_service.validate_slot_boundary(db, doctor_profile_id, start_time, end_time)
        if not is_valid:
            raise ValidationError("Invalid slot boundary or slot falls outside doctor working hours/leave.")

        # Check active hold
        existing_hold = hold_repository.get_active_hold_for_slot(db, doctor_profile_id, start_time, end_time)
        if existing_hold:
            raise ConflictError("Slot is currently held by another patient.")

        # Serialise the check-then-insert critical section: on PostgreSQL by the
        # doctor-row lock taken above (per doctor), on SQLite by the app-level lock,
        # which is its only concurrency guard.
        with _sqlite_booking_lock(db):
            # Re-check overlapping inside the lock to prevent TOCTOU race
            overlapping = appointment_repository.get_active_overlapping(
                db, doctor_profile_id, start_time, end_time, with_for_update=True
            )
            if overlapping:
                raise ConflictError("Slot is already booked.")

            appt = appointment_repository.create_no_commit(
                db=db,
                patient_id=patient_id,
                doctor_user_id=doctor.user_id,
                doctor_profile_id=doctor.id,
                start_time=start_time,
                end_time=end_time,
                status=AppointmentStatus.CONFIRMED,
                notes=req.notes,
            )
            self._stage_booking_notifications(db, appt)
            appointment_repository.commit_booking(db, appt)
        response = AppointmentResponse.model_validate(appt)
        self._safe_sync_calendar(db, appt, "created")
        return response

    def _stage_booking_notifications(self, db: Session, appt: Appointment) -> None:
        """Write BOOKING_CONFIRMATION and APPOINTMENT_REMINDER jobs for patient and doctor in
        the booking's own transaction, so the caller's commit persists the appointment and
        its jobs together. A crash can then never leave a booking nobody is told about: the
        jobs table is the outbox, and NotificationWorker delivers from it.

        The jobs go in a SAVEPOINT. If writing them fails, only the savepoint is rolled back
        and the booking still commits without them, because appointment success must not
        depend on notifications."""
        appointment_id = appt.id
        payload = {"appointment_id": appointment_id, "start_time": appt.start_time.isoformat()}
        try:
            with db.begin_nested():
                for recipient_id in (appt.patient_id, appt.doctor_id):
                    notification_service.queue_notification_no_commit(
                        db, appointment_id=appointment_id, recipient_id=recipient_id,
                        notification_type=NotificationType.BOOKING_CONFIRMATION,
                        payload=payload,
                    )
                reminder_service.schedule_appointment_reminder_no_commit(db, appt)
        except Exception:
            logger.exception(
                "Failed to queue booking notifications for appointment %s; booking it without them",
                appointment_id,
            )

    def _safe_sync_calendar(self, db: Session, appt: Appointment, operation: str) -> None:
        """Arm calendar work for an already-committed appointment. Runs strictly
        outside the appointment transaction and never calls the calendar
        provider inline — CalendarWorker does that later. Any failure here is
        logged and swallowed so calendar problems can never invalidate a
        committed appointment."""
        try:
            if operation == "created":
                calendar_service.sync_appointment_created(db, appt)
            elif operation == "rescheduled":
                calendar_service.sync_appointment_rescheduled(db, appt)
            elif operation == "cancelled":
                calendar_service.sync_appointment_cancelled(db, appt)
        except Exception:
            _abandon_failed_side_effect(db, appt, f"arm calendar {operation} sync")

    def _safe_queue_reschedule_notifications(
        self, db: Session, appt: Appointment, previous_start: datetime
    ) -> None:
        """Tell both parties the appointment moved (old and new time) and re-arm the reminder.

        Reminders already queued for the OLD time are superseded first —
        otherwise the patient is reminded about a time the appointment has
        moved away from. Best-effort, like every other post-commit side
        effect: a notification failure must not undo a committed reschedule.
        """
        try:
            notification_service.supersede_pending_notifications(
                db, appt.id, NotificationType.APPOINTMENT_REMINDER,
                reason="Superseded: appointment rescheduled.",
            )
            payload = {
                "appointment_id": appt.id,
                "previous_start_time": ensure_utc(previous_start).isoformat(),
                "start_time": ensure_utc(appt.start_time).isoformat(),
            }
            for recipient_id in (appt.patient_id, appt.doctor_id):
                notification_service.queue_notification(
                    db, appointment_id=appt.id, recipient_id=recipient_id,
                    notification_type=NotificationType.APPOINTMENT_RESCHEDULED,
                    payload=payload,
                )
            reminder_service.schedule_appointment_reminder(db, appt)
        except Exception:
            _abandon_failed_side_effect(db, appt, "queue reschedule notifications")

    def _safe_notify_waitlist(self, db: Session, appt: Appointment, freed_start: datetime) -> None:
        """A slot on the day of `freed_start` may have opened up: tell that day's waitlist.
        After the commit and best effort, so it can never undo the cancel or reschedule."""
        try:
            if appt.doctor is not None:
                waitlist_service.safe_notify(db, appt.doctor_profile_id, local_date(appt.doctor, freed_start))
        except Exception:
            logger.exception("Could not check the waitlist after appointment %s changed", appt.id)

    def _safe_queue_cancellation_notifications(self, db: Session, appt: Appointment) -> None:
        try:
            # An unsent confirmation would otherwise go out for an appointment
            # that no longer exists (worker backlog, or booking and cancelling
            # within one poll interval).
            for obsolete_type in (NotificationType.APPOINTMENT_REMINDER, NotificationType.BOOKING_CONFIRMATION):
                notification_service.supersede_pending_notifications(
                    db, appt.id, obsolete_type,
                    reason="Superseded: appointment cancelled.",
                )
            payload = {"appointment_id": appt.id, "original_start_time": appt.start_time.isoformat()}
            for recipient_id in (appt.patient_id, appt.doctor_id):
                notification_service.queue_notification(
                    db, appointment_id=appt.id, recipient_id=recipient_id,
                    notification_type=NotificationType.CANCELLATION,
                    payload=payload,
                )
        except Exception:
            _abandon_failed_side_effect(db, appt, "queue cancellation notifications")

    def reschedule_appointment(
        self, db: Session, appointment_id: str, user: User, req: AppointmentRescheduleRequest
    ) -> AppointmentResponse:
        appt = appointment_repository.get_by_id(db, appointment_id)
        if not appt:
            raise NotFoundError("Appointment not found.")
        # Same lock order as booking and leave creation (doctor row, then
        # appointment row); locking the appointment first could deadlock with a
        # leave creation that holds the doctor row and wants this appointment.
        if appt.doctor_profile_id:
            doctor_repository.get_by_id(db, appt.doctor_profile_id, with_for_update=True)
        appt = appointment_repository.get_by_id(db, appointment_id, with_for_update=True)
        if not appt:
            raise NotFoundError("Appointment not found.")

        # Authorization: Patient owner, Doctor owner, or Admin
        if user.role == UserRole.PATIENT and appt.patient_id != user.id:
            raise ForbiddenError("Not authorized to reschedule this appointment.")
        if user.role == UserRole.DOCTOR and appt.doctor_id != user.id:
            raise ForbiddenError("Not authorized to reschedule this appointment.")

        if appt.status == AppointmentStatus.CANCELLED:
            raise ValidationError("Cannot reschedule a cancelled appointment.")
        if appt.status == AppointmentStatus.COMPLETED:
            raise ValidationError("Cannot reschedule a completed appointment.")

        new_start_time = ensure_utc(req.new_start_time)
        new_end_time = ensure_utc(req.new_end_time)

        now = datetime.now(timezone.utc)
        if new_start_time <= now:
            raise ValidationError("Cannot reschedule to a time in the past.")

        doctor_profile_id = appt.doctor_profile_id
        if not doctor_profile_id:
            raise ValidationError("Appointment lacks doctor profile association.")

        # Validate boundary for new slot
        is_valid = slot_service.validate_slot_boundary(db, doctor_profile_id, new_start_time, new_end_time)
        if not is_valid:
            raise ValidationError("New slot boundary is invalid or falls outside working hours/leave.")

        # Check active hold for new slot
        existing_hold = hold_repository.get_active_hold_for_slot(db, doctor_profile_id, new_start_time, new_end_time)
        if existing_hold:
            raise ConflictError("Target slot is currently held by another patient.")

        # Check active overlapping appointment for new slot (excluding current appt)
        overlapping = appointment_repository.get_active_overlapping(
            db, doctor_profile_id, new_start_time, new_end_time, exclude_id=appt.id, with_for_update=True
        )
        if overlapping:
            raise ConflictError("Target slot is already booked.")

        previous_start = appt.start_time
        updated_appt = appointment_repository.reschedule(
            db=db, appointment=appt, new_start_time=new_start_time, new_end_time=new_end_time
        )
        response = AppointmentResponse.model_validate(updated_appt)
        self._safe_queue_reschedule_notifications(db, updated_appt, previous_start)
        self._safe_notify_waitlist(db, updated_appt, previous_start)
        self._safe_sync_calendar(db, updated_appt, "rescheduled")
        return response

    def cancel_appointment(
        self, db: Session, appointment_id: str, user: User, req: Optional[AppointmentCancelRequest] = None
    ) -> AppointmentResponse:
        appt = appointment_repository.get_by_id(db, appointment_id, with_for_update=True)
        if not appt:
            raise NotFoundError("Appointment not found.")

        # Authorization check
        if user.role == UserRole.PATIENT and appt.patient_id != user.id:
            raise ForbiddenError("Not authorized to cancel this appointment.")
        if user.role == UserRole.DOCTOR and appt.doctor_id != user.id:
            raise ForbiddenError("Not authorized to cancel this appointment.")

        if appt.status == AppointmentStatus.CANCELLED:
            raise ValidationError("Appointment is already cancelled.")
        if appt.status == AppointmentStatus.COMPLETED:
            raise ValidationError("Cannot cancel a completed appointment.")

        cancelled_appt = appointment_repository.cancel(
            db, appt, reason=req.cancellation_reason if req else None
        )
        response = AppointmentResponse.model_validate(cancelled_appt)
        self._safe_queue_cancellation_notifications(db, cancelled_appt)
        self._safe_notify_waitlist(db, cancelled_appt, cancelled_appt.start_time)
        self._safe_sync_calendar(db, cancelled_appt, "cancelled")
        return response

    def mark_no_show(self, db: Session, appointment_id: str, user: User) -> AppointmentResponse:
        """Record that the patient did not turn up. Only the appointment's doctor or an admin,
        only once the start time has passed (422 before), and only from CONFIRMED or
        RESCHEDULED (409 otherwise). Pending reminders are retired after the commit."""
        appt = appointment_repository.get_by_id(db, appointment_id, with_for_update=True)
        if not appt:
            raise NotFoundError("Appointment not found.")
        if user.role == UserRole.DOCTOR and appt.doctor_id != user.id:
            raise ForbiddenError("Not authorized to update this appointment.")
        if appt.status not in (AppointmentStatus.CONFIRMED, AppointmentStatus.RESCHEDULED):
            raise ConflictError(f"Only a confirmed or rescheduled appointment can be marked as a no-show, not {appt.status.value}.")
        if ensure_utc(appt.start_time) > datetime.now(timezone.utc):
            raise ValidationError("An appointment can only be marked as a no-show after its start time.")

        updated = appointment_repository.update_status(db, appt, AppointmentStatus.NO_SHOW)
        response = AppointmentResponse.model_validate(updated)
        try:
            notification_service.supersede_pending_notifications(
                db, updated.id, NotificationType.APPOINTMENT_REMINDER,
                reason="Superseded: the patient did not attend.",
            )
        except Exception:
            _abandon_failed_side_effect(db, updated, "retire reminders after a no-show")
        return response

    def get_appointment(self, db: Session, appointment_id: str, user: User) -> AppointmentResponse:
        appt = appointment_repository.get_by_id(db, appointment_id)
        if not appt:
            raise NotFoundError("Appointment not found.")

        if user.role == UserRole.PATIENT and appt.patient_id != user.id:
            raise ForbiddenError("Not authorized to access this appointment.")
        if user.role == UserRole.DOCTOR and appt.doctor_id != user.id:
            raise ForbiddenError("Not authorized to access this appointment.")

        return AppointmentResponse.model_validate(appt)

    def list_appointments(
        self,
        db: Session,
        user: User,
        doctor_id: Optional[str] = None,
        patient_id: Optional[str] = None,
        status_filter: Optional[AppointmentStatus] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        from_time: Optional[datetime] = None,
    ) -> Tuple[List[AppointmentResponse], int]:
        """A page of the appointments `user` may see, and the total that match."""
        filters = {"status_filter": status_filter, "limit": limit, "offset": offset, "from_time": from_time}
        if user.role == UserRole.PATIENT:
            filters["patient_id"] = user.id
        elif user.role == UserRole.DOCTOR:
            filters["doctor_user_id"] = user.id
        else:  # ADMIN
            if patient_id:
                filters["patient_id"] = patient_id
            elif doctor_id:
                filters["doctor_any_id"] = doctor_id

        appts, total = appointment_repository.list_page(db, **filters)
        return [AppointmentResponse.model_validate(a) for a in appts], total


appointment_service = AppointmentService()
