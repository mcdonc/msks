"""The tree's tagged list items: each listing's
:class:`~textual.widgets.ListItem` subclass carrying the row
facts its screen keys focus by and repaints from — the
workspace's id, the proxy's key, the placeholder's id, the audit
row's arrival order, the hold's id — as declared attributes the
type checker resolves, instead of attributes pinned onto a stock
``ListItem`` dynamically.

The focus helpers in
:mod:`msks.client.tui.consent_ui.focus` read the same attributes
through ``getattr`` (a list's children answer as plain widgets
whatever their class), so a screen's rows and its focus-keep
share one shape. Each screen constructs its own item class,
assigns the attributes, and reads them back through the typed
class on the paths that know it. The workspace page's action
rows stay outside this leaf: their keys are the page's own
vocabulary, and the page's actions module
(:mod:`msks.client.tui.workspace.actions`) carries the typed
classes the same way.
"""

from textual.widgets import ListItem


class RowItem(ListItem):
    """One workspaces-listing row (#348, #854): the workspace's
    id, the focus-keep's key, and the status's CSS class — the
    listing's swap reads the key, its repaint the class."""

    workspace_id: str
    row_key: tuple[str, str]
    status_class: str


class ProxyItem(ListItem):
    """One proxies-page row: the (workspace, id) key the page's
    focus-keep reads across a rebuild."""

    proxy_key: tuple[str, str]


class SecretItem(ListItem):
    """One secrets-page row: the placeholder's id, the focus-keep
    key across a rebuild."""

    secret_id: str


class EventItem(ListItem):
    """One audit row: the event's arrival order, the focus-keep
    key across the audit view's rebuilds."""

    event_seq: int


class RequestItem(ListItem):
    """One held-request row: the request's id, the verdicts'
    focus-keep key across a rebuild."""

    request_id: str


class RuleItem(ListItem):
    """One in-effect verdict row: the rule's id, the ``x`` key
    through the swap-safe read."""

    rule_id: str


class HoldItem(ListItem):
    """One decider queue row: the hold's id — the selection rides
    it across the queue's swaps (#467 review)."""

    hold_id: str
