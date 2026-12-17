"""The tree's forms (#309 create, #331 edit): the shared
label-plus-input walk, the create form with the catalog image
select, and the edit dialog seeded from a workspace's row —
extracted from the app shell so :mod:`msks.client.tui.main_app`
composes them.

Spatial navigation: the arrows and Enter move between a form's
controls in walk order (the app's own focus order; a hidden or
disabled control holds no focus, so the walk skips it), a closed
select answers up/down by walking the form, and Escape or q
cancels — no form traps focus.
"""

import asyncio
import re
from typing import TYPE_CHECKING

from rich.markup import escape
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Select, Static

from ..create import invoking_user
from ..images import (
    bare_image_refusal,
    ordered_image_rows,
    stamp_moment,
)
from .rows import clip, workspace_label
from .tree_app import TreeApp


class FormSelect(Select):
    """A form's select: stock Select with the walk's arrows kept
    — a closed select answers up/down by walking the form's fields
    (Enter or space opens the list; an open list keeps the stock
    arrows for its own rows). The create form's image select and
    the mint form's coverage and TTL selects (#393) ride this one
    shape."""

    BINDINGS = [
        Binding("up", "walk_previous", show=False),
        Binding("down", "walk_next", show=False),
    ]

    def action_walk_next(self) -> None:
        self.app.action_focus_next()

    def action_walk_previous(self) -> None:
        self.app.action_focus_previous()


class FormWalk:
    """The form screens' shared walk (#309, #393): the arrows and
    Enter move between a form's controls in walk order, and
    Escape or q cancels — the app's own focus order supplies the
    walk (a hidden control holds no focus, so a row a mode hides
    — the mint form's picker under the daemon-wide default — is
    skipped; a select keeps its own down while its list is open,
    and the mint form's picker leaves the walk at its edges).
    The screens re-declare the key bindings themselves: Textual
    merges ``BINDINGS`` from ``DOMNode`` bases alone, so a plain
    mixin's list would never reach the screen."""

    #: The tree app every host form stands in — annotation-only:
    #: the host screen's own app property answers at runtime, and
    #: the declaration lets the walk's actions resolve it.
    app: TreeApp

    if TYPE_CHECKING:
        # The modal screen's dismiss, borrowed for the checker:
        # the real method arrives through the host's ModalScreen
        # base (the mixin itself is never a screen).
        dismiss = ModalScreen.dismiss

    def __init__(self, submitted) -> None:
        super().__init__()
        self.submitted = submitted

    BINDINGS = [
        Binding("up", "walk_previous", show=False),
        Binding("down", "walk_next", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", show=False),
    ]

    def action_walk_next(self) -> None:
        """Down walks the form — the same walk Enter makes."""
        self.app.action_focus_next()

    def action_walk_previous(self) -> None:
        """Up walks the form back."""
        self.app.action_focus_previous()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter in a field moves the walk to the next control (the
        buttons included — the arrows make the same walk; the
        action is the app's, the screen hosts the binding)."""
        self.app.action_focus_next()

    def submit_id(self) -> str:
        """The primary button's id — the button row's submit
        target; the forms whose button reads differently override
        (the mint form's own name, the workspace form's mode
        pair)."""
        return "do-add"

    def submit(self) -> None:
        """The primary button's press — every concrete form's own
        (the create/edit exchange, the mint's flight, the two
        editors')."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """The buttons' row: the primary button submits, Cancel
        decides nothing (a form that guards its cancel overrides
        :meth:`action_cancel` — the mint form never cancels
        mid-flight)."""
        if event.button.id == self.submit_id():
            self.submit()
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        """Escape or q — the cancel button's own answer."""
        self.dismiss_with(None)

    def dismiss_with(self, answer: dict | None) -> None:
        """Dismiss and hand the answer to the callback (async —
        the exchange runs as a task, so the modal closes without
        waiting on it)."""
        self.dismiss()
        # Referenced under its own name: an unreferenced task can
        # be collected mid-await — and NOT ``_task``, which the
        # DOM's prune machinery reads (AwaitRemove awaits a
        # node's ``_task`` at removal): a task parked on an
        # exchange there would park the pump with it.
        self._submitted_task = asyncio.create_task(self.submitted(answer))


class SeededForm(FormWalk, ModalScreen[dict | None]):
    """The row editors' shared scaffold (#886, #890): one form a
    pushing page scopes to its workspace — the walk's keys and
    the one-row seed an edit hands in (None on the add path; the
    note's verb and the button's label read it). The mounts
    editor's form and the proxies page's form own this one shape
    between them. The keys are declared on a DOMNode base, so
    Textual's own merge carries them to every form below."""

    BINDINGS = [
        Binding("up", "walk_previous", show=False),
        Binding("down", "walk_next", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", show=False),
    ]

    def __init__(self, scope: dict, submitted, seed: dict | None = None):
        super().__init__(submitted)
        self.scope = scope
        self.seed = seed


#: The create form's fields (#309): the create body's optional
#: inputs in walk order — a short label at the left of each
#: row, the hint riding the input's placeholder (the image
#: select's hint is its blank prompt; the root/home hints carry
#: the MiB unit alone, the create-defaults fetch supplying the
#: number; the user placeholder is the invoking account at
#: mount).
FORM_FIELDS = (
    ("name", "name", "workspace name"),
    # The hint rides the expanded list's first row too, so the
    # asterisk legend sits exactly where the marked rows are
    ("image", "image ref", "the default image (* marks it)"),
    ("cpus", "vcpus", "default 4"),
    ("mem_mib", "memory", "MiB — 8192"),
    ("root_mib", "root", "MiB"),
    ("home_mib", "home", "MiB"),
    ("user", "user", "the account it seeds"),
)

#: The fields whose values must be whole numbers.
INT_FIELDS = frozenset({"cpus", "mem_mib", "root_mib", "home_mib"})

#: The bare-create refusal's empty-catalog note (#1531): where
#: the form points the operator when nothing exists to pick —
#: the images page's import, `i` from the list.
EMPTY_CATALOG_NOTE = (
    "the catalog holds no image — escape, then i opens the "
    "images page to import one"
)

#: The bare-create refusal's undesignated note (#1531): the
#: catalog holds several images and none is the default — the
#: select's own list, or the images page's designation.
NO_DEFAULT_NOTE = (
    "no image is the default — pick one, or set the default on the images page"
)

#: The fields an edit cannot move (#331): image and user are
#: create-time — the daemon answers a mutation with its named
#: 405, and the seed planted them at first boot — so the edit
#: dialog shows them read-only and a value that moved stays home
#: with the note naming it, never silently dropped. The sizes are
#: the editable half: they move through the resize route, which
#: owns the stopped-workspace rule. The name edits too (#1284):
#: it moves through the rename route, which touches the row
#: alone and serves any status.
CREATE_TIME_FIELDS = frozenset({"image", "user"})

#: The name's charset (#1284, the daemon's create rule mirrored,
#: ``WORKSPACE_ID_PATTERN`` in the server's schemas): lowercase
#: letters, digits, and hyphens, an honest letter or digit first.
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: The name's length bound (#1284, the daemon's own): at most 64
#: characters.
NAME_MAX = 64


#: The row keys the edit dialog's fields seed from (#331), in
#: form-field order — the sizes and topology read the row's own
#: facts, the image reads its hash, the user reads the login user.
EDIT_ROW_KEYS = {
    "name": "name",
    "image": "image_hash",
    "cpus": "cpus",
    "mem_mib": "mem_mib",
    "root_mib": "root_mib",
    "home_mib": "home_mib",
    "user": "login_user",
}

#: The seeds' fallbacks for a row that predates the field (#331):
#: a workspace without an image hash boots explicit kernel/rootfs
#: paths (the listing's own absent mark), and a row without a
#: login user predates per-workspace users (#248) — its user reads
#: as unset here; the ssh-key endpoint serves null and the client
#: dials root (#500).
EDIT_ROW_FALLBACKS = {"image": "-", "user": "-"}

#: The fields the edit's resize half lands (#331, #1284): the
#: form's fields minus the name (the rename's own half) and the
#: create-time ones (read-only, a value that moved is refused).
EDIT_SIZE_FIELDS = tuple(
    field
    for field, _label, _hint in FORM_FIELDS
    if field not in CREATE_TIME_FIELDS and field != "name"
)


def whole_number(value: str) -> bool:
    """Whether a form value is a whole number (the sizes and counts
    ride the wire as ints; ASCII digits only — int() refuses some
    unicode digits isdigit() accepts, and a paste can carry them)."""
    return value.isascii() and value.isdigit()


#: The sort floor for rows without a usable stamp (#186): the
#: oldest representable aware moment, so a missing or unparseable
#: stamp sorts below every dated row inside its distro group.
def imported_day(stamp: str | None) -> str:
    """One import stamp as a local calendar date, ``YYYY-MM-DD``,
    or ``-`` when the row carries no usable stamp — the column
    stays aligned at ten characters either way."""
    moment = stamp_moment(stamp)
    return moment.strftime("%Y-%m-%d") if moment is not None else "-"


def image_plain_refs(rows: list[dict]) -> dict[str, str]:
    """Each reference's plain-value holder: the first delivered
    row of the reference. The catalog lists a reference's rows
    oldest import first, and the daemon's name:version resolution
    scans that same order and picks the first it meets — so the
    plain reference and the daemon agree on which build it
    names. Two imports stamped the same moment tie into the
    cache directory's own order, and the daemon scans that same
    order too."""
    plain: dict[str, str] = {}
    for row in rows:
        plain.setdefault(f"{row['name']}:{row['version']}", row["hash"])
    return plain


def image_options(rows: list[dict]) -> list[tuple[str, str]]:
    """The image select's options from the catalog listing: the
    reference, the hash, and the import date as three columns
    (the hash keeps references that clip to the same 12 characters
    apart, the date tells two builds of one release apart), the
    designated default marked with a trailing asterisk, the rows
    ordered by :func:`ordered_image_rows`.

    A reference two entries share rides the hash in every value
    but one: the row the daemon's own name:version resolution
    picks keeps the plain reference, and every newer build of the
    same reference rides name@hash to resolve to exactly that
    entry."""
    plain = image_plain_refs(rows)
    options: list[tuple[str, str]] = []
    for row in ordered_image_rows(rows):
        ref = f"{row['name']}:{row['version']}"
        if plain[ref] == row["hash"]:
            value = ref
        else:
            value = f"{row['name']}@{row['hash']}"
        day = imported_day(row.get("imported"))
        label = f"{clip(ref)} {clip(row['hash'])} {day:<10}"
        if row.get("default"):
            label += " *"
        options.append((label, value))
    return options


def edit_seeds(row: dict) -> dict[str, str]:
    """The edit dialog's seeded values (#331): every form field's
    current value read off the workspace's row, as the field's
    own text — the sizes and topology as their numbers, a row
    that predates a field seeding its fallback."""
    seeds: dict[str, str] = {}
    for field, key in EDIT_ROW_KEYS.items():
        value = row.get(key)
        if value is None:
            value = EDIT_ROW_FALLBACKS.get(field, "")
        seeds[field] = str(value)
    return seeds


def edit_stop_question(row: dict) -> str:
    """The stop-and-resize question (#380): the workspace runs, its
    sizes move only while it is stopped, and Apply hands the stop
    to the operator to confirm instead of losing the edit to the
    refusal the stop answers."""
    return f"stop {workspace_label(row)} and resize?"


def edit_note(row: dict) -> str:
    """The edit dialog's note (#331, #1284): the title, then the
    rule the issue pins — which fields land live (the name and
    home size move now), which wait for a boot (root growth and
    topology at next boot), what Apply does with a running
    workspace (asks before stopping it for a sizes edit, #380),
    and which fields cannot change (the create-time ones, marked
    * on their labels). A · separator joins clauses within a line
    only; each line carries one topic. The explicit line breaks
    keep the form fitting 80x24 terminals whatever the
    workspace's name carries."""
    label = clip(workspace_label(row), 40)
    return (
        f"edit {label}\n"
        "the name and home size move now · root growth and topology "
        "at next boot\n"
        "a sizes edit asks before stopping a running VM · "
        "* = create-time"
    )


def name_error(value: str) -> str | None:
    """The name's constraints, checked where the operator can
    still edit (#1284, the daemon's create rule mirrored): the
    DNS-label charset and the 64-character bound. A blank value
    keeps the workspace's current name — the rename is a change
    the operator makes, not a field the body requires."""
    if not value:
        return None
    if len(value) > NAME_MAX or not NAME_PATTERN.match(value):
        return (
            "name: lowercase letters, digits, and hyphens — an "
            f"ASCII letter or digit first, at most {NAME_MAX} characters"
        )
    return None


class WorkspaceForm(FormWalk, ModalScreen[dict | None]):
    """The workspace form (#309 create, #331 edit): one
    label-plus-input row per field, in walk order, Enter and the
    arrows moving between them; the buttons submit and cancel.
    The form stands 80x24 terminals tall — every control, the
    buttons included, must stay on screen. The submitted body goes
    to the callback given at construction (the pushing screen owns
    the exchange and its flashes); local checks refuse here so the
    daemon only sees whole bodies.

    One implementation serves both surfaces: the create subclass
    (:class:`CreateScreen`) leaves every field open and submits
    the filled body; the edit subclass (:class:`EditScreen`)
    seeds every field from the workspace's row, marks the
    create-time fields read-only, and submits the changed sizes as
    a resize body (#331).
    """

    # The walk's keys: named here, not on FormWalk — Textual
    # merges BINDINGS from DOMNode bases alone (the mixin's
    # note records the rule), and the actions live there.
    BINDINGS = [
        Binding("up", "walk_previous", show=False),
        Binding("down", "walk_next", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", show=False),
    ]

    # -- the mode's hooks ------------------------------------------

    def form_note(self) -> str:
        """The note line's standing text: the form's title, or the
        rule the mode carries."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def field_label(self, field: str, label: str) -> str:
        """One field's label; an edit marks its create-time fields
        with the note's * legend."""
        return label

    def image_control(self, hint: str):
        """The image field's control."""
        return FormSelect([], prompt=hint, id="field-image", compact=True)

    def editable(self, field: str) -> bool:
        """Whether the operator can change the field here (an edit
        locks its create-time fields read-only)."""
        return True

    def image_value(self) -> str:
        """The image field's value — blank is the daemon's default
        image."""
        select = self.query_one("#field-image", Select)
        return "" if select.is_blank() else str(select.value)

    def first_field(self) -> str:
        """The field the walk starts from."""
        return "name"

    def form_mounted(self) -> None:
        """The mode's mount work, after the shared focus."""

    def submit_id(self) -> str:
        """The submit button's id."""
        return "do-create"

    def submit_label(self) -> str:
        """The submit button's label."""
        return "Create"

    def body(self) -> dict | None:
        """The submitted body; None (with the note naming the
        refusal) keeps the form standing."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    # -- the shared form ---------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="form"):
            yield Static(
                self.form_note(),
                id="form-note",
            )
            for field, label, hint in FORM_FIELDS:
                with Horizontal(classes="form-row"):
                    yield Static(
                        self.field_label(field, label), classes="form-label"
                    )
                    if field == "image":
                        yield self.image_control(hint)
                    else:
                        control = Input(
                            placeholder=hint,
                            id=f"field-{field}",
                            compact=True,
                        )
                        control.disabled = not self.editable(field)
                        yield control
            with Horizontal(id="form-buttons"):
                yield Button(
                    self.submit_label(),
                    id=self.submit_id(),
                    variant="primary",
                    compact=True,
                )
                yield Button("Cancel", id="do-cancel", compact=True)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(f"#field-{self.first_field()}", Input).focus()
        self.form_mounted()

    def note(self, text: str) -> None:
        """The form's note line: its title, or the local
        refusal that keeps a half-filled body home."""
        self.query_one("#form-note", Static).update(text)

    def field_value(self, field: str) -> str:
        """One field's value, stripped — the image select's blank
        (no pick) stays the daemon's default image."""
        if field == "image":
            return self.image_value()
        return self.query_one(f"#field-{field}", Input).value.strip()

    def land_value(self, field: str, value: str, body: dict) -> bool:
        """One filled value into the body; False (with the note
        naming it) on a local refusal. Blank stays unset."""
        if not value:
            return True
        if field in INT_FIELDS and not whole_number(value):
            self.note(f"{field}: a whole number, or leave it blank")
            return False
        body[field] = int(value) if field in INT_FIELDS else value
        return True

    def submit(self) -> None:
        """Hand the body to the callback, or keep the form on a
        local refusal."""
        body = self.body()
        if body is not None:
            self.dismiss_with(body)


class CreateScreen(WorkspaceForm):
    """The create form (#309): every field open, blank fields left
    to the daemon's defaults, the image picked from the catalog."""

    #: The catalog rows the hint landed (#1531): None until the
    #: images answer arrives, then the listing the bare-create
    #: refusal reads.
    image_rows: list[dict] | None = None

    def form_note(self) -> str:
        return "create a workspace"

    def body(self) -> dict | None:
        """The create body: only the fields the operator filled
        (blank stays the daemon's default), whole numbers and
        the name's grammar checked locally — the daemon's
        validation stays the authority."""
        error = name_error(self.field_value("name"))
        if error is not None:
            self.note(error)
            return None
        body: dict = {}
        for field, _label, _hint in FORM_FIELDS:
            if not self.land_value(field, self.field_value(field), body):
                return None
        if "name" not in body:
            self.note("a workspace name is required")
            return None
        return body

    def submit(self) -> None:
        """Hand the body to the callback, or keep the form on a
        local refusal: the body's own first (#1530), then the
        bare-create one (#1531) — a blank image field the daemon
        has no default image for stays home with the note naming
        the images page."""
        body = self.body()
        if body is None:
            return
        refusal = bare_image_refusal(
            body.get("image"),
            self.image_rows,
            EMPTY_CATALOG_NOTE,
            NO_DEFAULT_NOTE,
        )
        if refusal is not None:
            self.note(refusal)
            return
        self.dismiss_with(body)

    def form_mounted(self) -> None:
        self.query_one("#field-user", Input).placeholder = invoking_user()
        self.run_worker(self.load_hints, exclusive=True)

    async def load_hints(self) -> None:
        """The form's daemon hints: the image select's catalog and
        the size placeholders' defaults. A refusal keeps the form
        standing — blank fields still create against the daemon's
        defaults."""
        try:
            rows = await self.app.data.images()
        except Exception as exc:
            self.note(f"image list failed: {escape(str(exc))}")
        else:
            self.image_rows = rows
            self.query_one("#field-image", Select).set_options(
                image_options(rows)
            )
        try:
            defaults = await self.app.data.create_defaults()
        except Exception as exc:
            self.note(f"defaults failed: {escape(str(exc))}")
        else:
            self.size_placeholders(defaults)

    def size_placeholders(self, defaults: dict) -> None:
        """The root/home placeholders: the MiB unit beside the
        default a blank field lands on."""
        for field in ("root_mib", "home_mib"):
            self.query_one(
                f"#field-{field}", Input
            ).placeholder = f"MiB — {defaults[field]}"


class EditScreen(WorkspaceForm):
    """The edit dialog (#331, #1284): the create form's layout
    seeded from the workspace's row. The name and the sizes are
    editable — the name submits through the rename route that
    touches the row alone, the sizes as a resize body through the
    route that owns the stopped-workspace rule — and the
    create-time fields (image, user) are marked * and read-only:
    a value that moved is refused with the note naming it, never
    silently dropped. The walk skips the read-only rows (a
    disabled control cannot hold focus), so the arrows move
    between the name, the sizes, and the buttons alone."""

    def __init__(self, row: dict, submitted) -> None:
        self.row = row
        self.seeded = edit_seeds(row)
        super().__init__(submitted)

    def form_note(self) -> str:
        return edit_note(self.row)

    def field_label(self, field: str, label: str) -> str:
        if field in CREATE_TIME_FIELDS:
            return f"{label} *"
        return label

    def image_control(self, hint: str):
        """The image field as a read-only line: the row's image
        hash, not a catalog pick — the create-time image cannot
        move, so the select that would offer a new one stays out."""
        control = Input(placeholder=hint, id="field-image", compact=True)
        control.value = self.seeded["image"]
        control.disabled = True
        return control

    def editable(self, field: str) -> bool:
        return field not in CREATE_TIME_FIELDS

    def image_value(self) -> str:
        return self.query_one("#field-image", Input).value.strip()

    def first_field(self) -> str:
        """The walk starts on the name (#1284): the first row the
        editor opens — the label the operator most often edits."""
        return "name"

    def submit_id(self) -> str:
        return "do-apply"

    def submit_label(self) -> str:
        return "Apply"

    def form_mounted(self) -> None:
        """Seed every plain field with the workspace's current
        values — the prefill the issue pins (the image seeds in
        its own read-only control)."""
        for field, _label, _hint in FORM_FIELDS:
            if field != "image":
                self.query_one(f"#field-{field}", Input).value = self.seeded[
                    field
                ]

    def body(self) -> dict | None:
        """The edit body: the changed name and the changed sizes.
        A create-time field that moved (a programmatic set — the
        dialog's own fields are read-only) stays home with the
        note naming it, and a body with nothing changed stays home
        too: the nothing-to-do refusal, said locally where the
        operator can still edit."""
        moved = self.refused_create_time()
        if moved is not None:
            self.note(
                f"{moved} is create-time — delete and recreate the "
                "workspace to change it"
            )
            return None
        body: dict = {}
        if not self.changed_name(body):
            return None
        if not self.changed_sizes(body):
            return None
        if not body:
            self.note("nothing to edit — change the name or a size, or cancel")
            return None
        return body

    def refused_create_time(self) -> str | None:
        """The first create-time field whose value moved, else None
        — the dialog's own fields are read-only, so a move is a
        programmatic set, and the submit refuses it by name."""
        for field in sorted(CREATE_TIME_FIELDS):
            if self.field_value(field) != self.seeded[field]:
                return field
        return None

    def changed_name(self, body: dict) -> bool:
        """The changed name into the body (#1284); False (with the
        note naming the refusal) on a value the daemon's grammar
        refuses. A blank value or one left at its seed rides
        nothing — the rename moves only what the operator
        changed, and a blank keeps the workspace's name."""
        value = self.field_value("name")
        error = name_error(value)
        if error is not None:
            self.note(error)
            return False
        if value and value != self.seeded["name"]:
            body["name"] = value
        return True

    def changed_sizes(self, body: dict) -> bool:
        """Land the changed sizes into ``body``; False (with the
        note naming the refusal) on a junk value. A field left at
        its seeded value rides nothing — the resize moves only
        what the operator changed. The name's row is not a size;
        :meth:`changed_name` owns it."""
        for field in EDIT_SIZE_FIELDS:
            value = self.field_value(field)
            if value != self.seeded[field]:
                if not self.land_value(field, value, body):
                    return False
        return True
