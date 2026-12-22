from app.mission04.reminder_scheduler import Mission04ReminderScheduler
from app.mission05.database import Mission05Database
from app.mission05.repository import Mission05Repository


class Mission05RecoveryScheduler(Mission04ReminderScheduler):
    mission_label = "Mission 05"
    recovery_lease_name = "mission05-recovery-alerts"
    login_reminder_enabled = False

    def __init__(self, database: Mission05Database, **kwargs) -> None:
        super().__init__(database, **kwargs)
        self.repository = Mission05Repository(database)
