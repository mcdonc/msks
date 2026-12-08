"""The workspace image catalog (#40).

Images are container-image tars (`podman load` compatible) in
the containerDisk convention: one layer
whose root carries ``boot/vmlinuz``, ``boot/initrd.img``,
``disk/rootfs.ext4``, and ``disk/image.json`` (schema 2). The store
lives under ``<state_dir>/images``:

- ``<sha256>/`` — the per-hash boot-file cache: the unpacked kernel,
  initrd, rootfs, the image manifest, and an ``imported`` stamp
  (when the archive last came in, #186). Workspace launches read
  only these; nothing unpacks on the launch path.
- ``archive-<sha256>.tar`` — the imported archive itself (the
  artifact users copy around and export).
- ``default`` — a one-line file naming the default image's hash.

The catalog is the filesystem: directories are self-describing
(``image.json`` inside), hash-keyed, and crash-safe — an interrupted
import leaves a cache dir without a complete file set, which
``list_images`` ignores until the import re-runs.

#1438's lines-gate split of the one-file module: the rows and
their files live in :mod:`msks.imagestore.catalog`, the archive
import pipeline in :mod:`msks.imagestore.importing`; the daemon's
API routes, the conformance checker, and the suites keep
importing the names through ``msks.imagestore`` the way they
always did.
"""

from .catalog import (
    IMPORTED_STAMP as IMPORTED_STAMP,
)
from .catalog import (
    ImageCollision as ImageCollision,
)
from .catalog import (
    ImageError as ImageError,
)
from .catalog import (
    ImageRecord as ImageRecord,
)
from .catalog import (
    default_image as default_image,
)
from .catalog import (
    images_dir as images_dir,
)
from .catalog import (
    list_images as list_images,
)
from .catalog import (
    load_record as load_record,
)
from .catalog import (
    read_override as read_override,
)
from .catalog import (
    remove as remove,
)
from .catalog import (
    rename_image as rename_image,
)
from .catalog import (
    resolve as resolve,
)
from .catalog import (
    resolve_hash as resolve_hash,
)
from .catalog import (
    set_default as set_default,
)
from .catalog import (
    sweep_crash_leftovers as sweep_crash_leftovers,
)
from .catalog import (
    unset_default as unset_default,
)
from .importing import (
    BoundedReader as BoundedReader,
)
from .importing import (
    PrefixedReader as PrefixedReader,
)
from .importing import (
    fetch_archive as fetch_archive,
)
from .importing import (
    fetch_verify_context as fetch_verify_context,
)
from .importing import (
    hash_file as hash_file,
)
from .importing import (
    import_archive as import_archive,
)
from .importing import (
    is_url as is_url,
)
from .importing import (
    stage_member as stage_member,
)
from .importing import (
    stream_to as stream_to,
)
from .importing import (
    walk_archive as walk_archive,
)
from .importing import (
    warm_import as warm_import,
)
