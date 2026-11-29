"""Resume/archive plumbing that is safe to change only under the validator gate.

This module intentionally contains no migration policy.  The policy lives in
the non-migratable validator so a change to this plumbing cannot expand the set
of files eligible for checkpoint migration.
"""

from __future__ import annotations
