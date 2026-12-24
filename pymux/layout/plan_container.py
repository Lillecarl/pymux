"""
Draw a plan: every pane where the layout says it goes.

One container for two axes, doing what `ScrollableStrip` does for one.
A layout says where every pane is (`measure`) and where the view sits
on the plane (`look_at`); this puts each pane's container at its
rectangle, less the view's offset. Lillecarl/pyterm#219.

**There is one coordinate space, the real one.** A pane that has
scrolled half off the left is written at a negative position, and the
renderer reads only the rectangle it is going to show, so the cells
outside it are written into a dictionary nobody reads.
`pymux/layout/strip.py` says at length why the other way -- draw on a screen
of your own and copy the visible part over -- costs six kinds of bug,
one for each thing that hangs on a screen.

**A pane with no part of it in the view is not written at all.** The
clipping above is what makes a half-visible pane free; a pane that is
wholly outside is a different thing, because building its rows and
spelling its cells happens before any of them is thrown away.
Lillecarl/pyterm#226.

**A pane that is half in the view is shaded at its cut edge**, so that
a person can see it is cut. The shade is not here: the panes are drawn
in a later pass of `Screen.draw_all_floats` than this method runs in,
so the pane's own container registers it after itself
(`pymux/layout/cut_shade.py`). Lillecarl/pyterm#224, Lillecarl/pyterm#618.

**It holds the plan it drew.** A title bar is drawn *during* a frame,
inside one of these panes, so anything drawn in a frame can ask this
what the frame is: `select-pane -L` and a title bar then read the same
answer, which is the whole point of the work.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from time import monotonic
from typing import TYPE_CHECKING, Any, override

from prompt_toolkit.application import get_app
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.key_binding import KeyBindingsBase
from prompt_toolkit.layout import screen as screen_module
from prompt_toolkit.layout.containers import Container, to_container
from prompt_toolkit.layout.dimension import Dimension as D
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Char, Screen, WritePosition
from prompt_toolkit.mouse_events import MouseEvent

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone
    from prompt_toolkit.layout.containers import AnyContainer

    from .divided import Divided
    from .strip import Strip
    from .zoomed import Zoomed

from .plane import Glide, Line, Pane, Plan, View
from .rects import Rect

__all__ = ["PlanContainer"]


class LineHandler:
    """
    The mouse handler of a line a drag moves. It carries the shape of a
    pointer over the line: `Terminals` reads it off the handler under the
    pointer, so a line something covers shows no shape. Lillecarl/pyterm#821.
    """

    __slots__ = ("line", "on_line", "pointer_shape")

    def __init__(self, on_line: Callable[[Line, MouseEvent], NotImplementedOrNone], line: Line) -> None:
        assert line.seam is not None
        self.on_line = on_line
        self.line = line
        self.pointer_shape = line.seam.pointer_shape

    def __call__(self, event: MouseEvent) -> NotImplementedOrNone:
        return self.on_line(self.line, event)


class PlanContainer(Container):
    """
    Show a view of a plan.

    :param layout: What says where the panes are. It answers
        `measure(available)` with a `Plan`, and
        `look_at(plan, view, focus)` with the plane coordinate that
        goes at the top left of the view.
    :param containers: One container for each pane, by pane. A slot
        holding a stack draws the pane it shows and no other, so the
        containers of the panes behind it are never asked to draw.
    :param tell_its_size: Called as `(pane, rect)` for every pane of
        the plan on every frame, drawn or not. **The plan is what sizes
        a pane**, and that has to be true of a pane it does not draw:
        the program in it needs the size it will be shown at, or it
        writes for a screen of the wrong shape until somebody looks at
        it. Decision 6 of `docs/layout-engine-plan.md`, and the fault
        the end to end checks caught when this container started
        skipping what nobody can see.
    :param view: Where this client looks at the plane. **It outlives
        this container**, which is why a caller owns it: the
        containers are built again whenever the arrangement changes
        shape, and a view of its own went back to the origin every
        time. Without one, this makes its own and a person scrolls a
        strip that forgets.
    :param room: How big the plane is, as a callable. **A plan is
        measured for the plane and drawn in the view**, and those are
        two sizes as soon as two clients of different sizes watch one
        window: a pane has one pty, so it has one size, and a client
        too small to see all of it scrolls. Without one the write
        position is the plane, which is what every client had while
        the plane was the smallest of them.
    """

    def __init__(
        self,
        layout: Divided | Strip | Zoomed,
        containers: Mapping[Any, AnyContainer],
        tell_its_size: Callable[[Any, Rect], None] | None = None,
        view: View | None = None,
        room: Callable[[], Size] | None = None,
        glide_time: Callable[[], float] = lambda: 0.0,
        clock: Callable[[], float] | None = None,
        on_line: Callable[[Line, MouseEvent], NotImplementedOrNone] | None = None,
        line_z_index: int = 0,
    ) -> None:
        #: Hears the mouse over a line that has a seam, from a draw at
        #: `line_z_index`: a bar a pane draws over the line comes later
        #: than the line, and would take its cells. Lillecarl/pyterm#774.
        self.on_line = on_line
        self.line_z_index = line_z_index
        #: How long the view takes to glide to a new place, in seconds,
        #: as a callable because an option sets it while this stands.
        self.glide_time = glide_time
        self.clock = clock
        self.layout = layout
        self.containers = {pane: to_container(container) for pane, container in containers.items()}
        self.tell_its_size = tell_its_size
        self.room = room

        #: Where this client looks at the plane, and how much of it it
        #: can see. A frame writes the size before it reads it, so a
        #: fresh view says nothing until one is drawn.
        self.view = View() if view is None else view

        #: The plan of the frame being drawn, for anything drawn inside
        #: it to read. `None` before the first frame.
        self.plan: Plan | None = None

        #: The size of the plane that plan was measured for. A title
        #: bar drawn in this frame reads the plan rather than working
        #: it out again, and this is what says the plan is still the
        #: answer: a client that resized between two frames has a plan
        #: of the size it was. Lillecarl/pyterm#219.
        self.measured_for: Size | None = None

    def __repr__(self) -> str:
        return "PlanContainer(%r)" % (self.layout,)

    @override
    def reset(self) -> None:
        for container in self.containers.values():
            container.reset()

    @override
    def preferred_width(self, max_available_width: int) -> D:
        """
        Whatever it is given.

        The view scrolls, so it does not ask for the width the plan
        wants. Asking would make every parent try to supply it, which
        is the behaviour this exists to avoid.
        """
        return D(min=1)

    @override
    def preferred_height(self, width: int, max_available_height: int) -> D:
        "Whatever it is given, for the same reason."
        return D(min=1)

    @override
    def write_to_screen(
        self,
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        erase_bg: bool,
        z_index: int | None,
    ) -> None:
        "Measure the plan, move the view onto the focus, and draw."
        seen = Size(rows=write_position.height, columns=write_position.width)
        plane = seen if self.room is None else self.room()

        # The last plan, when nothing moved: what it already answered
        # stays answered, which is every title bar's neighbours on an
        # idle frame. Lillecarl/pyterm#580.
        plan = self.layout.measure(plane)
        if self.plan is None or not plan.same_as(self.plan):
            self.plan = plan
        self.measured_for = plane

        self.view.size = seen
        self.view.offset = self.layout.look_at(self.plan, self.view, self.focused_pane())
        shown = self._glide()
        view = self.view.shown_rect

        self._draw_lines(self.plan.lines, screen, mouse_handlers, write_position, parent_style, view, z_index)

        # **Told before culled, and over every slot.** A pane under a
        # higher plane still has a pty and a size it comes back to, so
        # the size goes to every pane of every slot whether or not a
        # cell of it reaches the screen. Lillecarl/pyterm#357.
        if self.tell_its_size is not None:
            for slot, rect in self.plan.rects.items():
                # Every pane of the slot, shown or not, because a
                # hidden pane that already has the size it will be
                # shown at is revealed without a resize.
                for pane in slot.panes:
                    self.tell_its_size(pane, rect)

        # **What a higher plane covers whole is not drawn.** Carl:
        # "ideally we'd walk this backwards as well so we don't bother
        # computing things from lower planes that are entirely
        # invisible". `drawn()` is that walk. With one plane it answers
        # the plan's own rectangles, which is every plan built today.
        # Lillecarl/pyterm#230, Lillecarl/pyterm#357.
        for slot, rect in self.plan.drawn().items():
            if not rect.overlaps(view):
                # **A pane no part of which is in the view is not
                # drawn.** Writing it costs far more than the cells it
                # throws away: every row of it is built out of the
                # screen first, and every cell of those rows is
                # spelled. A strip of sixteen columns showed two of
                # them and paid three times what sixteen visible panes
                # of a divided window cost. Lillecarl/pyterm#226.
                #
                # A pane that is *partly* in the view is drawn whole
                # and clipped, which is what the plane rests on.
                #
                # The cursor follows: nothing sets `show_cursor` unless
                # a window drew one, so a focused pane out of the view
                # leaves the cursor hidden. That is the decision
                # Lillecarl/pyterm#203 made inside `ScrollablePane`.
                continue

            container = self.containers.get(slot.shown)
            if container is None:
                # A pane the caller gave no container for. Nothing can
                # be drawn for it, and a frame is not the place to find
                # that out.
                continue

            container.write_to_screen(
                screen,
                mouse_handlers,
                WritePosition(
                    xpos=write_position.xpos + rect.x - shown.x,
                    ypos=write_position.ypos + rect.y - shown.y,
                    width=rect.width,
                    height=rect.height,
                ),
                parent_style,
                erase_bg,
                z_index,
            )

    def _draw_lines(
        self,
        lines: tuple[Line, ...],
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        view: Rect,
        z_index: int | None,
    ) -> None:
        """
        Fill the gaps the layout left, with the lines of its plan.

        **A pane knows nothing about borders**, so this is where they
        are drawn, before the panes: a pane draws over its own
        rectangle, and a bar over the gap above or below it, and both
        win where they meet a line.

        A line that reaches into the view is written whole and the part
        outside it lands in a dictionary the renderer never reads. A
        line with no part of it in the view is not written at all: a
        strip draws one down the right of every column, and the columns
        it has scrolled past are most of them. Lillecarl/pyterm#226.
        """
        style = (parent_style + " class:border").strip()
        measure = screen.max_column_index
        handled = []

        for line in lines:
            if not line.rect.overlaps(view):
                continue

            char = Char(line.char, style)
            top = write_position.ypos + line.rect.y - view.y
            left = write_position.xpos + line.rect.x - view.x

            right = left + line.rect.width - 1
            if self.on_line is not None and line.seam is not None:
                handled.append(
                    (
                        max(left, write_position.xpos),
                        min(right + 1, write_position.xpos + write_position.width),
                        max(top, write_position.ypos),
                        min(top + line.rect.height, write_position.ypos + write_position.height),
                        LineHandler(self.on_line, line),
                    )
                )
            for y in range(top, top + line.rect.height):
                row = screen.data_buffer[y]
                for x in range(left, right + 1):
                    row[x] = char
                # The renderer reads a row only as far as its measure.
                # `Screen.reach` inline: this runs for every row of
                # every line, and the row now holds `right`, so its
                # first measure is its last cell.
                reached = measure.get(y)
                if reached is None:
                    measure[y] = screen_module._last_column(row)
                elif reached < right:
                    measure[y] = right

        if handled:

            def handle() -> None:
                for region in handled:
                    mouse_handlers.set_mouse_handler_for_range(*region)

            # The parent's z plus the lines', as a pane's bars take the
            # parent's plus theirs: a body drawn late draws them again.
            screen.draw_with_z_index(z_index=(z_index or 0) + self.line_z_index, draw_func=handle)

    def _glide(self) -> Point:
        """
        Where this frame draws the view, on its way to `view.offset`.

        A move eases out over `glide_time`: fast first, so the view
        answers the key at once, and slow at the end, so the eye sees
        where it stops. A new target mid-glide starts from where the
        view is drawn, so the view never jumps. Every frame of a glide
        but the last asks for the next one.
        """
        view = self.view
        target = view.offset
        duration = self.glide_time()
        # The module's `monotonic`, looked up now: a container is built
        # again with every change of shape, so a test patches the name.
        now = (self.clock or monotonic)()

        if view.shown is None or duration <= 0:
            view.glide = None
        elif view.glide is None or view.glide.target != target:
            view.glide = Glide(view.shown, target, now) if view.shown != target else None

        shown = target
        if view.glide is not None:
            start = view.glide.start
            done = (now - view.glide.started) / duration
            if done >= 1:
                view.glide = None
            else:
                eased = 1 - (1 - done) ** 3
                shown = Point(
                    x=round(start.x + (target.x - start.x) * eased),
                    y=round(start.y + (target.y - start.y) * eased),
                )
                get_app().invalidate()

        view.shown = shown
        return shown

    def focused_pane(self) -> Pane | None:
        """
        Which pane has the keyboard, if one here does.

        `None` while a command line or a dialog holds it, and then the
        view stays where it is.
        """
        focused = get_app().layout.current_window

        for pane, container in self.containers.items():
            if _holds(container, focused):
                return pane
        return None

    @override
    def is_modal(self) -> bool:
        return False

    @override
    def get_key_bindings(self) -> KeyBindingsBase | None:
        return None

    @override
    def get_children(self) -> list[Container]:
        return list(self.containers.values())


def _holds(container: Container, window: Container) -> bool:
    "Whether this container is that window, or holds it somewhere below."
    if container is window:
        return True
    return any(_holds(child, window) for child in container.get_children())
