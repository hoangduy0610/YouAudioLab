"""ProcessingJob domain service — submit, cancel, retry, publish."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from django.db import IntegrityError, transaction

from apps.core.errors import (
    ActiveJobExistsError,
    InvalidStateTransitionError,
    NotFoundError,
    SegmentDeletedError,
    SegmentRevisionConflictError,
    ValidationError,
)
from apps.core.storage import StoragePort
from apps.processing.media import pcm_wav_bytes, wav_publish_decision
from apps.processing.models import ProcessingArtifact, ProcessingJob
from apps.workspace.models import AudioSegment, ProjectSettings, VideoSource
from apps.workspace.services.membership import MembershipService

_ACTIVE = {ProcessingJob.Status.QUEUED, ProcessingJob.Status.RUNNING}
_TERMINAL = {
    ProcessingJob.Status.SUCCEEDED,
    ProcessingJob.Status.FAILED,
    ProcessingJob.Status.STALE,
    ProcessingJob.Status.CANCELLED,
}


class JobService:
    def __init__(self, storage: StoragePort) -> None:
        self.storage = storage
        self.memberships = MembershipService()

    def get(self, job_id: uuid.UUID) -> ProcessingJob:
        try:
            return ProcessingJob.objects.get(pk=job_id)
        except ProcessingJob.DoesNotExist as exc:
            raise NotFoundError("Job not found", details={"job_id": str(job_id)}) from exc

    def get_artifact(self, artifact_id: uuid.UUID) -> ProcessingArtifact:
        try:
            return ProcessingArtifact.objects.get(pk=artifact_id)
        except ProcessingArtifact.DoesNotExist as exc:
            raise NotFoundError(
                "Artifact not found",
                details={"artifact_id": str(artifact_id)},
            ) from exc

    def list_for_segment(self, segment_id: uuid.UUID) -> list[ProcessingJob]:
        return list(
            ProcessingJob.objects.filter(segment_id=segment_id).order_by("-created_at")
        )

    def list_for_project(self, project_id: uuid.UUID) -> list[ProcessingJob]:
        return list(
            ProcessingJob.objects.filter(project_id=project_id).order_by("-created_at")
        )

    def _load_segment_context(
        self,
        segment_id: uuid.UUID,
    ) -> tuple[AudioSegment, VideoSource, ProjectSettings]:
        try:
            segment = AudioSegment.objects.select_related("source").get(pk=segment_id)
        except AudioSegment.DoesNotExist as exc:
            raise NotFoundError(
                "Segment not found",
                details={"segment_id": str(segment_id)},
            ) from exc
        source = segment.source
        try:
            settings = ProjectSettings.objects.get(pk=source.project_id)
        except ProjectSettings.DoesNotExist as exc:
            raise NotFoundError(
                "Project settings not found",
                details={"project_id": str(source.project_id)},
            ) from exc
        return segment, source, settings

    def _find_active(
        self,
        segment_id: uuid.UUID,
        expected_revision: int,
        job_type: str = ProcessingJob.JobType.EXTRACT_SEGMENT_AUDIO,
    ) -> ProcessingJob | None:
        return ProcessingJob.objects.filter(
            segment_id=segment_id,
            expected_revision=expected_revision,
            job_type=job_type,
            status__in=list(_ACTIVE),
        ).first()

    def _config_snapshot(self, settings: ProjectSettings) -> dict[str, Any]:
        return {
            "output_format": settings.output_format,
            "encoding": settings.encoding,
            "sample_rate_hz": settings.sample_rate_hz,
            "channels": settings.channels,
            "loudness_normalization": settings.loudness_normalization,
        }

    def submit(
        self,
        *,
        segment_id: uuid.UUID,
        expected_definition_revision: int,
        actor_user_id: uuid.UUID,
        idempotency_key: str | None = None,
    ) -> ProcessingJob:
        if expected_definition_revision is None:
            raise ValidationError(
                "expected_definition_revision is required",
                details={
                    "fields": [
                        {
                            "field": "expected_definition_revision",
                            "code": "REQUIRED",
                        }
                    ]
                },
            )

        segment, source, settings = self._load_segment_context(segment_id)
        self.memberships.require_owner(source.project_id, actor_user_id)
        self.memberships.require_active_project(source.project_id)

        if segment.deleted_at is not None:
            raise SegmentDeletedError(
                "Segment is soft-deleted",
                details={"segment_id": str(segment_id)},
            )
        if segment.definition_revision != expected_definition_revision:
            raise SegmentRevisionConflictError(
                "Segment definition_revision conflict",
                details={
                    "segment_id": str(segment_id),
                    "current_definition_revision": segment.definition_revision,
                    "expected_definition_revision": expected_definition_revision,
                },
            )

        existing = self._find_active(
            segment_id,
            expected_definition_revision,
            ProcessingJob.JobType.EXTRACT_SEGMENT_AUDIO,
        )
        if existing is not None:
            raise ActiveJobExistsError(
                "Active job already exists for this segment revision",
                details={
                    "job_id": str(existing.id),
                    "segment_id": str(segment_id),
                    "expected_revision": expected_definition_revision,
                },
            )

        try:
            with transaction.atomic():
                job = ProcessingJob.objects.create(
                    segment=segment,
                    source=source,
                    project_id=source.project_id,
                    expected_revision=segment.definition_revision,
                    job_type=ProcessingJob.JobType.EXTRACT_SEGMENT_AUDIO,
                    start_seconds=segment.start_seconds,
                    end_seconds=segment.end_seconds,
                    config_snapshot=self._config_snapshot(settings),
                    idempotency_key=idempotency_key,
                    status=ProcessingJob.Status.QUEUED,
                    attempt_n=1,
                )
        except IntegrityError as exc:
            active = self._find_active(
                segment_id,
                expected_definition_revision,
                ProcessingJob.JobType.EXTRACT_SEGMENT_AUDIO,
            )
            raise ActiveJobExistsError(
                "Active job already exists for this segment revision",
                details={
                    "job_id": str(active.id) if active else None,
                    "segment_id": str(segment_id),
                    "expected_revision": expected_definition_revision,
                },
            ) from exc

        segment.processing_status = AudioSegment.ProcessingStatus.PROCESSING
        segment.current_job = job
        segment.save(update_fields=["processing_status", "current_job", "updated_at"])
        return job

    def submit_extract_batch(
        self,
        *,
        segment_ids: list[uuid.UUID],
        actor_user_id: uuid.UUID,
        project_id: uuid.UUID,
    ) -> tuple[list[ProcessingJob], int]:
        """Queue extract jobs with one membership check and one active-job lookup."""
        if not segment_ids:
            return [], 0
        self.memberships.require_owner(project_id, actor_user_id)
        self.memberships.require_active_project(project_id)
        try:
            settings = ProjectSettings.objects.get(pk=project_id)
        except ProjectSettings.DoesNotExist as exc:
            raise NotFoundError(
                "Project settings not found",
                details={"project_id": str(project_id)},
            ) from exc
        snapshot = self._config_snapshot(settings)
        rows = AudioSegment.objects.select_related("source").filter(
            id__in=segment_ids,
            source__project_id=project_id,
            deleted_at__isnull=True,
        )
        by_id = {row.id: row for row in rows}
        active = set(
            ProcessingJob.objects.filter(
                segment_id__in=list(by_id),
                job_type=ProcessingJob.JobType.EXTRACT_SEGMENT_AUDIO,
                status__in=list(_ACTIVE),
            ).values_list("segment_id", "expected_revision")
        )
        skipped = 0
        pending: list[AudioSegment] = []
        seen: set[uuid.UUID] = set()
        for seg_id in segment_ids:
            segment = by_id.get(seg_id)
            if segment is None or seg_id in seen:
                skipped += 1
                continue
            seen.add(seg_id)
            if (segment.id, segment.definition_revision) in active:
                skipped += 1
                continue
            pending.append(segment)
        created: list[ProcessingJob] = []
        for segment in pending:
            try:
                with transaction.atomic():
                    job = ProcessingJob.objects.create(
                        segment=segment,
                        source=segment.source,
                        project_id=segment.source.project_id,
                        expected_revision=segment.definition_revision,
                        job_type=ProcessingJob.JobType.EXTRACT_SEGMENT_AUDIO,
                        start_seconds=segment.start_seconds,
                        end_seconds=segment.end_seconds,
                        config_snapshot=snapshot,
                        status=ProcessingJob.Status.QUEUED,
                        attempt_n=1,
                    )
                    segment.processing_status = AudioSegment.ProcessingStatus.PROCESSING
                    segment.current_job = job
                    segment.save(
                        update_fields=["processing_status", "current_job", "updated_at"]
                    )
            except IntegrityError:
                skipped += 1
                continue
            created.append(job)
        return created, skipped

    def _lock_segment_then_job(
        self, job_id: uuid.UUID
    ) -> tuple[AudioSegment, ProcessingJob]:
        peek = ProcessingJob.objects.filter(pk=job_id).first()
        if peek is None:
            raise NotFoundError("Job not found", details={"job_id": str(job_id)})

        try:
            segment = AudioSegment.objects.select_for_update().get(pk=peek.segment_id)
        except AudioSegment.DoesNotExist as exc:
            raise NotFoundError(
                "Segment not found",
                details={"segment_id": str(peek.segment_id)},
            ) from exc

        try:
            job = ProcessingJob.objects.select_for_update().get(pk=job_id)
        except ProcessingJob.DoesNotExist as exc:
            raise NotFoundError("Job not found", details={"job_id": str(job_id)}) from exc
        return segment, job

    def mark_running(self, job_id: uuid.UUID) -> ProcessingJob:
        with transaction.atomic():
            segment, job = self._lock_segment_then_job(job_id)
            if job.status == ProcessingJob.Status.RUNNING:
                return job
            if job.status != ProcessingJob.Status.QUEUED:
                raise InvalidStateTransitionError(
                    "Only QUEUED jobs can start",
                    details={"job_id": str(job_id), "status": job.status},
                )
            if job.cancel_requested_at is not None:
                job.status = ProcessingJob.Status.CANCELLED
                job.finished_at = datetime.now(timezone.utc)
                job.save(update_fields=["status", "finished_at"])
                if segment.current_job_id == job.id:
                    segment.current_job = None
                    segment.save(update_fields=["current_job", "updated_at"])
                return job

            job.status = ProcessingJob.Status.RUNNING
            job.started_at = datetime.now(timezone.utc)
            job.save(update_fields=["status", "started_at"])
            return job

    def cancel(self, job_id: uuid.UUID, *, actor_user_id: uuid.UUID) -> ProcessingJob:
        with transaction.atomic():
            segment, job = self._lock_segment_then_job(job_id)
            self.memberships.require_owner(job.project_id, actor_user_id)
            self.memberships.require_active_project(job.project_id)

            if job.status == ProcessingJob.Status.CANCELLED:
                return job

            if job.status in {
                ProcessingJob.Status.SUCCEEDED,
                ProcessingJob.Status.FAILED,
                ProcessingJob.Status.STALE,
            }:
                raise InvalidStateTransitionError(
                    "Cannot cancel a terminal job",
                    details={"job_id": str(job_id), "status": job.status},
                )

            if job.cancel_requested_at is None:
                job.cancel_requested_at = datetime.now(timezone.utc)

            if job.status == ProcessingJob.Status.QUEUED:
                job.status = ProcessingJob.Status.CANCELLED
                job.finished_at = datetime.now(timezone.utc)
                if job.job_type == ProcessingJob.JobType.TRANSCRIBE_SEGMENT_AUDIO:
                    if segment.current_asr_job_id == job.id:
                        segment.current_asr_job = None
                        segment.save(update_fields=["current_asr_job", "updated_at"])
                else:
                    if segment.current_job_id == job.id:
                        segment.current_job = None
                    if segment.processing_status == AudioSegment.ProcessingStatus.PROCESSING:
                        segment.processing_status = AudioSegment.ProcessingStatus.PENDING
                    segment.save()

            job.save()
            return job

    def retry(
        self,
        job_id: uuid.UUID,
        *,
        actor_user_id: uuid.UUID,
        idempotency_key: str | None = None,
    ) -> ProcessingJob:
        old = self.get(job_id)
        self.memberships.require_owner(old.project_id, actor_user_id)
        self.memberships.require_active_project(old.project_id)

        if old.status in _ACTIVE:
            raise InvalidStateTransitionError(
                "Cannot retry an active job",
                details={"job_id": str(job_id), "status": old.status},
            )

        segment, source, settings = self._load_segment_context(old.segment_id)
        if segment.deleted_at is not None:
            raise SegmentDeletedError(
                "Segment is soft-deleted",
                details={"segment_id": str(segment.id)},
            )
        if segment.definition_revision != old.expected_revision:
            raise SegmentRevisionConflictError(
                "Segment revision moved; cannot retry obsolete job",
                details={
                    "job_id": str(job_id),
                    "job_expected_revision": old.expected_revision,
                    "current_definition_revision": segment.definition_revision,
                },
            )

        existing = self._find_active(segment.id, old.expected_revision, old.job_type)
        if existing is not None:
            raise ActiveJobExistsError(
                "Active job already exists for this segment revision",
                details={
                    "job_id": str(existing.id),
                    "segment_id": str(segment.id),
                    "expected_revision": old.expected_revision,
                },
            )

        snap = dict(old.config_snapshot or {})
        if old.job_type == ProcessingJob.JobType.TRANSCRIBE_SEGMENT_AUDIO:
            if segment.current_artifact_id is None:
                from apps.core.errors import ArtifactRequiredError

                raise ArtifactRequiredError(
                    "Segment has no current verified audio artifact",
                    details={"segment_id": str(segment.id)},
                )
            snap["artifact_id"] = str(segment.current_artifact_id)
            art = ProcessingArtifact.objects.filter(pk=segment.current_artifact_id).first()
            if art is not None:
                snap["artifact_checksum"] = art.checksum
        else:
            snap = self._config_snapshot(settings)

        try:
            with transaction.atomic():
                new_job = ProcessingJob.objects.create(
                    segment=segment,
                    source=source,
                    project_id=source.project_id,
                    expected_revision=old.expected_revision,
                    job_type=old.job_type,
                    start_seconds=segment.start_seconds,
                    end_seconds=segment.end_seconds,
                    config_snapshot=snap,
                    idempotency_key=idempotency_key,
                    status=ProcessingJob.Status.QUEUED,
                    attempt_n=old.attempt_n + 1,
                    retry_of=old,
                )
                if old.job_type == ProcessingJob.JobType.TRANSCRIBE_SEGMENT_AUDIO:
                    segment.current_asr_job = new_job
                    segment.save(update_fields=["current_asr_job", "updated_at"])
                else:
                    segment.processing_status = AudioSegment.ProcessingStatus.PROCESSING
                    segment.current_job = new_job
                    segment.save(
                        update_fields=["processing_status", "current_job", "updated_at"]
                    )
                return new_job
        except IntegrityError as exc:
            active = self._find_active(segment.id, old.expected_revision, old.job_type)
            raise ActiveJobExistsError(
                "Active job already exists for this segment revision",
                details={"job_id": str(active.id) if active else None},
            ) from exc

    def fail(
        self,
        job_id: uuid.UUID,
        *,
        error_code: str,
        error_message: str,
    ) -> ProcessingJob:
        with transaction.atomic():
            segment, job = self._lock_segment_then_job(job_id)
            if job.status in _TERMINAL:
                raise InvalidStateTransitionError(
                    "Job already terminal",
                    details={"job_id": str(job_id), "status": job.status},
                )
            job.status = ProcessingJob.Status.FAILED
            job.error_code = error_code
            job.error_message = error_message
            job.finished_at = datetime.now(timezone.utc)
            job.save()
            if job.job_type == ProcessingJob.JobType.TRANSCRIBE_SEGMENT_AUDIO:
                if segment.current_asr_job_id == job.id:
                    segment.current_asr_job = None
                    segment.save(update_fields=["current_asr_job", "updated_at"])
                return job
            if segment.current_job_id == job.id:
                segment.current_job = None
            segment.processing_status = AudioSegment.ProcessingStatus.FAILED
            segment.save()
            return job

    def _finalize_if_obsolete(
        self, segment: AudioSegment, job: ProcessingJob, now: datetime
    ) -> bool:
        """End ``job`` as STALE or CANCELLED when it must not publish; caller holds the locks.

        A revision mismatch is STALE even when cancel was also requested (a bound edit
        does both); cancel alone applies only while the revision still matches.
        """
        if (
            segment.deleted_at is not None
            or segment.definition_revision != job.expected_revision
        ):
            job.status = ProcessingJob.Status.STALE
            job.finished_at = now
            job.save(update_fields=["status", "finished_at"])
            self._clear_segment_current_job_if_matches(segment, job)
            return True

        if job.cancel_requested_at is not None:
            job.status = ProcessingJob.Status.CANCELLED
            job.finished_at = now
            job.save(update_fields=["status", "finished_at"])
            self._clear_segment_current_job_if_matches(segment, job)
            if segment.processing_status == AudioSegment.ProcessingStatus.PROCESSING:
                segment.processing_status = AudioSegment.ProcessingStatus.PENDING
                segment.save(update_fields=["processing_status", "updated_at"])
            return True
        return False

    def is_obsolete(self, job_id: uuid.UUID) -> bool:
        """Cheap read-only check workers poll mid-work: cancelled, or revision moved on."""
        row = (
            ProcessingJob.objects.filter(pk=job_id)
            .values(
                "status",
                "cancel_requested_at",
                "expected_revision",
                "segment__definition_revision",
                "segment__deleted_at",
            )
            .first()
        )
        if row is None or row["status"] in _TERMINAL:
            return True
        return (
            row["cancel_requested_at"] is not None
            or row["segment__deleted_at"] is not None
            or row["segment__definition_revision"] != row["expected_revision"]
        )

    def finish_if_obsolete(self, job_id: uuid.UUID) -> ProcessingJob:
        """Worker stopped early: record STALE/CANCELLED. No-op if already terminal."""
        with transaction.atomic():
            segment, job = self._lock_segment_then_job(job_id)
            if job.status not in _TERMINAL:
                self._finalize_if_obsolete(segment, job, datetime.now(timezone.utc))
            return job

    def publish(
        self,
        job_id: uuid.UUID,
        *,
        storage_key: str,
        file_size_bytes: int | None = None,
        checksum: str | None = None,
    ) -> ProcessingJob:
        """Publish only when expected_revision still matches and segment is live."""
        with transaction.atomic():
            segment, job = self._lock_segment_then_job(job_id)

            if job.status in _TERMINAL:
                raise InvalidStateTransitionError(
                    "Job already terminal",
                    details={"job_id": str(job_id), "status": job.status},
                )

            now = datetime.now(timezone.utc)

            if self._finalize_if_obsolete(segment, job, now):
                return job

            if not self.storage.exists(storage_key):
                return self._fail_publish(
                    segment,
                    job,
                    now,
                    error_code="ARTIFACT_MISSING",
                    error_message=f"storage_key not found: {storage_key}",
                )

            data = self.storage.get(storage_key)
            actual_size = len(data)
            digest = hashlib.sha256(data).hexdigest()
            if file_size_bytes is not None and file_size_bytes != actual_size:
                return self._fail_publish(
                    segment,
                    job,
                    now,
                    error_code="SIZE_MISMATCH",
                    error_message=(
                        f"file_size_bytes {file_size_bytes} does not match "
                        f"stored bytes ({actual_size})"
                    ),
                )
            supplied = (checksum or "").strip().lower()
            if checksum is not None and supplied != digest:
                return self._fail_publish(
                    segment,
                    job,
                    now,
                    error_code="CHECKSUM_MISMATCH",
                    error_message="checksum does not match stored bytes",
                )
            snap = job.config_snapshot or {}
            output_format = str(snap.get("output_format", "WAV"))
            expected_duration = max(float(job.end_seconds) - float(job.start_seconds), 0.0)
            expected_rate = int(snap.get("sample_rate_hz", 16000))
            expected_channels = int(snap.get("channels", 1))
            incomplete, header_rate, header_channels = wav_publish_decision(
                data,
                expected_duration_seconds=expected_duration,
                output_format=output_format,
                expected_sample_rate_hz=expected_rate,
                expected_channels=expected_channels,
            )
            if incomplete is not None:
                if incomplete == "AUDIO_FORMAT_MISMATCH":
                    message = (
                        "stored WAV sample rate, channel count, or sample width "
                        f"does not match the job ({expected_rate} Hz, "
                        f"{expected_channels} ch, 16-bit PCM)"
                    )
                else:
                    message = (
                        "stored audio is empty, unreadable, truncated, or shorter "
                        f"than the job cut ({expected_duration:.3f}s)"
                    )
                return self._fail_publish(
                    segment,
                    job,
                    now,
                    error_code=incomplete,
                    error_message=message,
                )
            artifact = ProcessingArtifact.objects.create(
                job=job,
                storage_key=storage_key,
                format=output_format,
                sample_rate_hz=int(header_rate if header_rate is not None else expected_rate),
                channels=int(
                    header_channels if header_channels is not None else expected_channels
                ),
                file_size_bytes=actual_size,
                checksum=digest,
                verified=True,
            )

            job.status = ProcessingJob.Status.SUCCEEDED
            job.finished_at = now
            job.error_code = None
            job.error_message = None
            job.save()

            segment.current_job = job
            segment.current_artifact = artifact
            segment.processing_status = AudioSegment.ProcessingStatus.COMPLETED
            segment.save()
            return job

    def simulate_worker_success(
        self,
        job_id: uuid.UUID,
        *,
        payload: bytes | None = None,
    ) -> ProcessingJob:
        job = self.mark_running(job_id)
        if job.status == ProcessingJob.Status.CANCELLED:
            return job
        storage_key = (
            f"projects/{job.project_id}/segments/{job.segment_id}/"
            f"jobs/{job.id}/audio.wav"
        )
        if payload is None:
            duration = max(float(job.end_seconds) - float(job.start_seconds), 0.05)
            snap = job.config_snapshot or {}
            payload = pcm_wav_bytes(
                duration_seconds=duration,
                sample_rate_hz=int(snap.get("sample_rate_hz", 16000)),
                channels=int(snap.get("channels", 1)),
            )
        self.storage.put(storage_key, payload)
        return self.publish(job.id, storage_key=storage_key)

    def _fail_publish(
        self,
        segment: AudioSegment,
        job: ProcessingJob,
        now: datetime,
        *,
        error_code: str,
        error_message: str,
    ) -> ProcessingJob:
        """Reject publication. No artifact row is created and verified stays unset."""
        job.status = ProcessingJob.Status.FAILED
        job.error_code = error_code
        job.error_message = error_message
        job.finished_at = now
        job.save()
        segment.processing_status = AudioSegment.ProcessingStatus.FAILED
        self._clear_segment_current_job_if_matches(segment, job)
        segment.save()
        return job

    def _clear_segment_current_job_if_matches(
        self,
        segment: AudioSegment,
        job: ProcessingJob,
    ) -> None:
        if segment.current_job_id == job.id:
            segment.current_job = None
            segment.save(update_fields=["current_job", "updated_at"])
