from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import func, select, update

from app.infrastructure.db.job_lifecycle import claim_job, complete_job, fail_job
from app.infrastructure.db.models import JobRecord


class _AvailableDispatch:
    available = True


@pytest.mark.integration
def test_query_admission_retains_capacity_across_retry_until_terminal(client) -> None:
    settings = client.app.state.settings
    client.app.state.settings = replace(
        settings,
        messaging=replace(
            settings.messaging,
            durable_query_dispatch=True,
            query_admission_enabled=True,
            query_global_limit=1,
            query_per_owner_limit=1,
        ),
    )
    client.app.state.job_queue = None
    client.app.state.outbox_dispatch = _AvailableDispatch()
    try:
        accepted = client.post(
            "/api/v1/threads", json={"content": "First accepted query?"}
        )
        assert accepted.status_code == 201, accepted.text

        async def _retry_job() -> None:
            async with client.app.state.session_factory() as session:
                job = await session.scalar(
                    select(JobRecord).where(
                        JobRecord.job_type == "query", JobRecord.status == "queued"
                    )
                )
                assert job is not None
                job_id = job.id
                lease = await claim_job(session, job_id=job_id)
                assert lease is not None
                assert await fail_job(
                    session,
                    lease=lease,
                    error="temporary failure",
                    retryable=True,
                    base_backoff_seconds=1,
                    max_backoff_seconds=1,
                )
                await session.commit()

                # Make the genuine lifecycle retry immediately claimable; no sleep.
                await session.execute(
                    update(JobRecord)
                    .where(JobRecord.id == job_id)
                    .values(available_at=func.now())
                )
                await session.commit()
                retry_status, retry_attempts = (
                    await session.execute(
                        select(JobRecord.status, JobRecord.attempts).where(
                            JobRecord.id == job_id
                        )
                    )
                ).one()
                assert retry_status == "queued"
                assert retry_attempts == 1

        client.portal.call(_retry_job)
        competing = client.post("/api/v1/threads", json={"content": "Competing query?"})
        assert competing.status_code == 429, competing.text

        async def _complete_retried_job() -> None:
            async with client.app.state.session_factory() as session:
                job = await session.scalar(
                    select(JobRecord).where(
                        JobRecord.job_type == "query", JobRecord.status == "queued"
                    )
                )
                assert job is not None
                lease = await claim_job(session, job_id=job.id)
                assert lease is not None and lease.attempt == 2
                assert await complete_job(session, lease=lease)
                await session.commit()

        client.portal.call(_complete_retried_job)
        after_terminal = client.post(
            "/api/v1/threads", json={"content": "Capacity after terminal?"}
        )
        assert after_terminal.status_code == 201, after_terminal.text
    finally:
        client.app.state.settings = settings
        client.app.state.outbox_dispatch = None
