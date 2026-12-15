from utils import jobs


def run(args=None):
    """system_jobs:clear removes finished jobs from the Background tasks list."""
    if isinstance(args, str) and args.strip().lower() == "clear":
        jobs.clear_finished()
        return {"status": 200, "message": "Cleared finished tasks."}
    return {"status": 400, "message": "Usage: system_jobs:clear"}
