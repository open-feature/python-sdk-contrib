import importlib.resources
from pathlib import Path


def get_features_path() -> str:
    """Return the path to the bundled feature files directory."""
    ref = (
        importlib.resources.files("openfeature.contrib.tools.flagd.testkit")
        / "features"
    )
    return str(ref)


def load_testkit_flags(feature_file: str | None = None) -> str:
    """Load the flags for a feature file as a string.

    A feature `<name>.feature` uses `<name>-flags.json` when the harness ships one,
    and the shared testkit-flags.json otherwise.
    """
    flag_data = (
        importlib.resources.files("openfeature.contrib.tools.flagd.testkit")
        / "flag_data"
    )
    if feature_file:
        ref = flag_data / f"{Path(feature_file).stem}-flags.json"
        if ref.is_file():
            return ref.read_text(encoding="utf-8")
    return (flag_data / "testkit-flags.json").read_text(encoding="utf-8")
