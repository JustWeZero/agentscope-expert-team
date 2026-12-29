"""The request transaction holds the admission decision until its receipt commits."""

import os


def accepting(db):
    if os.getenv("TASK_ADMISSION_OPEN") != "1":
        return False
    if os.getenv("AET_DEPLOYMENT") != "compose":
        return True
    return db.execute("SELECT public.deployment_accepting()").fetchone()[0] is True
