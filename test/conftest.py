import hypothesis
from datetime import timedelta


# Hardware simulation tests run long and their timing varies, so low deadlines cause flakiness.
hypothesis.settings.register_profile("default", deadline=timedelta(seconds=1))
hypothesis.settings.load_profile("default")

hypothesis.settings.register_profile(
    "ci",
    derandomize=True,  # reproducible runs in CI
    max_examples=100,  # don't do too much tests
    deadline=None,  # avoid flakiness due to runner variability
)
