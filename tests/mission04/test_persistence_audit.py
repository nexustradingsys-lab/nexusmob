from datetime import timedelta

import pytest
import sqlite3

from app.mission04.models import (
    PersistenceAttemptOutcome,
    PersistenceAttemptType,
    PersistenceEntityType,
)
from tests.mission04.conftest import (
    BASE,
    make_evaluation,
    make_signal,
)


def test_evaluation_persistence_attempt_audit_is_idempotent(repo):
    from tests.mission04.conftest import arm_session

    arm_session(repo)
    evaluation = make_evaluation()
    assert repo.persist_evaluation(
        evaluation,
        attempted_at=BASE,
    ) is True
    assert repo.persist_evaluation(
        evaluation,
        attempted_at=BASE + timedelta(seconds=5),
    ) is False

    audit = repo.persistence_audit(
        PersistenceEntityType.EVALUATION,
        evaluation.evaluation_id,
    )
    assert audit.original_event_at == evaluation.created_at
    assert audit.first_persisted_at == BASE
    assert audit.last_retry_at == BASE + timedelta(seconds=5)
    assert audit.retry_count == 1
    assert [attempt.attempt_type for attempt in audit.attempts] == [
        PersistenceAttemptType.INITIAL,
        PersistenceAttemptType.RETRY,
    ]
    assert [attempt.outcome for attempt in audit.attempts] == [
        PersistenceAttemptOutcome.SUCCESS,
        PersistenceAttemptOutcome.DUPLICATE,
    ]


def test_signal_persistence_attempt_audit_preserves_first_event_time(repo):
    arm = repo
    from tests.mission04.conftest import arm_session

    arm_session(arm)
    evaluation = make_evaluation()
    assert repo.persist_evaluation(evaluation) is True
    signal = make_signal()
    assert repo.persist_signal(signal, attempted_at=BASE) is True
    assert repo.persist_signal(
        signal,
        attempted_at=BASE + timedelta(minutes=1),
    ) is False

    audit = repo.persistence_audit(PersistenceEntityType.SIGNAL, signal.signal_id)
    assert audit.original_event_at == signal.created_at
    assert audit.first_persisted_at == BASE
    assert audit.retry_count == 1


def test_persistence_attempt_table_is_append_only(db, repo):
    from tests.mission04.conftest import arm_session

    arm_session(repo)
    evaluation = make_evaluation()
    assert repo.persist_evaluation(evaluation) is True
    with db.connection() as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE persistence_attempts SET outcome = 'FAILURE'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "DELETE FROM persistence_attempts"
            )
