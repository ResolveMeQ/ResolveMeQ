from celery import shared_task
import logging

logger = logging.getLogger(__name__)


@shared_task
def sweep_autonomy_demotions():
    from policies.earned_autonomy import sweep_demotions

    n = sweep_demotions()
    logger.info("autonomy demotion sweep demoted=%s", n)
    return n
