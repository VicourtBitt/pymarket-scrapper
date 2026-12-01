"""Identity resolution: link scraped records to an external database.

See ARCHITECTURE_ROADMAP.md section 6.
"""

from identity.config import IdentityConfig, load_identity_config
from identity.scoring import Decision, decide, score
from identity.source import ExternalSource
from identity.sync import IdentitySync, SyncResult
