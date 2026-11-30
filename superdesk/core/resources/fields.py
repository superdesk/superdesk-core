import sys
import warnings
from typing import TYPE_CHECKING
from superdesk.core.types import fields as _fields

if TYPE_CHECKING:
    # PyCharm and type checkers parse this block statically for autocomplete,
    # but it is completely skipped at runtime.
    from superdesk.core.types.fields import *  # noqa: F401, F403

warnings.warn(
    "'superdesk.core.resources.fields' is deprecated; "
    "use 'superdesk.core.types.fields' instead.",
    DeprecationWarning,
    stacklevel=2,
)

sys.modules[__name__] = _fields
