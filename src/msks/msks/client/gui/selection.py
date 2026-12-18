"""The workspace list's selection seam (#939, #1537): what the
operator holds on the table — the selected rows and the current
cell — read for the page's actions and restored across the
listing's rebuilds. A hold is a workspace id, not a row number:
the rebuild re-lands each hold on its workspace's new place, and
a workspace the new listing dropped simply loses its hold. The
multi-row hold (#1537) is the same seam read whole: the selected
rows in table order are the batch delete's targets.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time (#927).
"""

from PySide6 import QtCore

from .listcells import ACTION_COLUMN, NAME_COLUMN, ROW_ID_ROLE
from .listtable import ListTable


class SelectionHold:
    """The table-hold protocol a listing screen mixes in: the
    screen owns the ``table`` (rows keyed by workspace id under
    ``ROW_ID_ROLE``), and the mixin reads, holds, and restores
    what the operator holds on it. Plain protocol, no Qt base:
    the host widget stays the screen's own."""

    #: The listing table the holds read — the host screen's own.
    table: ListTable

    def held_workspace(self) -> tuple[str, str] | None:
        """The workspace the detail strip reads (#940, #972):
        the current row's — else the first selected row's — id
        and label."""
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if not rows:
            return None
        row = self.table.currentIndex().row()
        if row not in rows:
            row = rows[0]
        name = self.table.item(row, NAME_COLUMN)
        if name is None:
            return None
        return name.data(ROW_ID_ROLE), name.text()

    def selected_workspaces(self) -> list[tuple[str, str]]:
        """The selected workspaces' ids and labels in table
        order (#1537): the batch delete's targets — a row with
        no name item selects nothing."""
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        return [
            (item.data(ROW_ID_ROLE), item.text())
            for row in rows
            if (item := self.table.item(row, NAME_COLUMN)) is not None
        ]

    def held_rows(self) -> tuple[set[str], tuple[str, int] | None]:
        """What the operator holds on the table (#939): the rows
        selected — as their workspaces' ids — and the current
        cell, the form that survives a rebuild. A row with no
        name item holds nothing."""
        held: set[str] = set()
        for index in self.table.selectedIndexes():
            name = self.table.item(index.row(), NAME_COLUMN)
            if name is not None:
                held.add(name.data(ROW_ID_ROLE))
        current = self.table.currentIndex()
        now = None
        if current.isValid():
            name = self.table.item(current.row(), NAME_COLUMN)
            if name is not None:
                now = (name.data(ROW_ID_ROLE), current.column())
        return held, now

    def restore_rows(
        self, held: tuple[set[str], tuple[str, int] | None]
    ) -> None:
        """The held rows back on the rebuilt table (#939): each
        whole row on its workspace's new place, the current cell
        with it. A workspace the new listing dropped simply loses
        its hold."""
        held_rows, now = held
        rows = self.row_ids()
        self.restore_selection(held_rows, rows)
        self.restore_current(now, rows)

    def row_ids(self) -> dict[str, int]:
        """The workspace id per table row (#939): where each
        hold lands after a rebuild."""
        return {
            name.data(ROW_ID_ROLE): row
            for row in range(self.table.rowCount())
            if (name := self.table.item(row, NAME_COLUMN)) is not None
        }

    def restore_selection(self, held: set[str], rows: dict[str, int]) -> None:
        """The held rows back (#939): the whole set at once, each
        row every cell of it, so a hold the new listing dropped
        clears rather than lingers on whatever row landed under
        its slot."""
        selection = QtCore.QItemSelection()
        for workspace in held:
            row = rows.get(workspace)
            if row is not None:
                selection.select(
                    self.table.model().index(row, 0),
                    self.table.model().index(row, ACTION_COLUMN),
                )
        self.table.selectionModel().select(
            selection,
            QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )

    def restore_current(
        self, now: tuple[str, int] | None, rows: dict[str, int]
    ) -> None:
        """The held current cell back (#939, #1537): on its
        workspace's row when the listing still carries it, else
        gone — not onto whatever row landed under the old slot.
        ``NoUpdate`` carries the current cell alone, so the
        selection the rebuild just restored stands."""
        if now is None:
            return  # pragma: no cover — no current cell to hold:
            # the first-row hold sets one from the first listing
            # that shows rows, and an empty answer skips the
            # rebuild whole, so only a Qt-internal clear (none
            # our UI performs) reaches this arm.
        if now[0] in rows:
            self.table.selectionModel().setCurrentIndex(
                self.table.model().index(rows[now[0]], now[1]),
                QtCore.QItemSelectionModel.SelectionFlag.NoUpdate,
            )
        else:
            self.table.selectionModel().clearCurrentIndex()
