"""Start the existing auto-checker in the serving process, even before HTTP traffic."""

# The watch cache and the polling loop have a single owner on this service.
workers = 1


def post_worker_init(worker):
    from app import start_auto_checker

    start_auto_checker()
