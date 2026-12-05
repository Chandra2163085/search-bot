import logging

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import utcnow
from .digests import deliver_digest, search_digest

logger = logging.getLogger(__name__)


def build_scheduler(db, discovery, mailer):
    settings = db.settings
    scheduler = BlockingScheduler(
        timezone=settings.zone,
        executors={name: ThreadPoolExecutor(1) for name in ("search", "delivery")},
        job_defaults={"coalesce": True, "max_instances": 1},
    )

    def daily(name, clock, operation, service):
        def run():
            day = utcnow().astimezone(settings.zone).date()
            try:
                operation(db, service, day)
            except Exception as exc:
                logger.warning("event=%s_failed error_type=%s", name, type(exc).__name__)

        scheduler.add_job(run, CronTrigger(hour=clock.hour, minute=clock.minute, timezone=settings.zone),
                          id=name, executor=name)

    daily("search", settings.digest_search_at, search_digest, discovery)
    daily("delivery", settings.digest_delivery_at, deliver_digest, mailer)
    return scheduler

