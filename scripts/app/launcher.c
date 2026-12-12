/*
 * The msks.app launcher (#1452, from the #1450 spike's
 * launcher.c): the bundle's main executable — a Mach-O stub,
 * because codesign needs one to carry the hardened-runtime
 * flag and the entitlements, and because LaunchServices hands
 * the main executable no arguments (so the interpreter cannot
 * be told "run the GUI" by any file named in the Info.plist).
 *
 * One source, three builds (scripts/build-app.sh compiles all
 * three):
 *
 *   -DMSKS_MODE_GUI       Contents/MacOS/msks
 *   -DMSKS_MODE_CLI       Contents/Resources/bin/msks
 *   -DMSKS_MODE_TERMPOPUP Contents/Resources/bin/msks-term-popup
 *
 * The GUI build defaults to the `gui` subcommand — a double-
 * click arrives with no arguments — and passes any arguments
 * through after it (`msks.app/Contents/MacOS/msks --help`
 * renders the gui command's help; the Qt import lives inside
 * run(), which --help never reaches, so no window opens). Its
 * first argument may be --cli: the stub then runs the plain
 * CLI with the rest of the arguments and no default
 * subcommand, so phase 2's optional terminal link can point
 * at the app binary itself. Its first argument may be
 * --start-vm (#1459): the login agent's `open` hands the app
 * that word, and the stub execs the start arm instead of the
 * GUI — `python -m msks.client.hostsetup_macos.startvm`, the
 * module that runs the bundled `limactl start` headless and
 * exits. The word never reaches Python: the stub consumes it
 * here, the same way --cli is consumed. Its first argument may
 * also be --version (#1464): the terminal gesture
 * `msks.app/Contents/MacOS/msks --version` names the app's
 * release without a window — the stub runs the plain CLI and
 * lets the word pass through to it, where the root callback's
 * own --version flag prints and exits. The two Resources/bin
 * builds are the CLI entry points the wheel's console scripts
 * would have provided (pip's wrappers are deleted: their
 * shebangs name the staging path); they exec the same bundled
 * interpreter over the same modules the entry points name —
 * msks.client.cli and msks.client.term_popup.
 *
 * Every build scrubs the session's Python variables (a user
 * shell around a GUI launch must not steer the bundled
 * interpreter), refuses the user site-packages, and execs the
 * bundled python-build-standalone interpreter. exec keeps one
 * process: the PID LaunchServices registered for the app is
 * the PID the Qt event loop runs in, which is what ties the
 * window to the bundle's name in the menu bar, the Dock, and
 * Cmd-Tab (the #1048 shim's two-process shape lost exactly
 * that).
 *
 * Build: clang -O2 -arch arm64 -mmacosx-version-min=15.0
 */

#define _DARWIN_C_SOURCE 1

#include <errno.h>
#include <libgen.h>
#include <mach-o/dyld.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

extern char **environ;

/* The interpreter the stub execs, derived from the stub's own
 * directory — never from the caller's cwd, so the bundle runs
 * from anywhere it is dragged. The two layouts:
 *
 *   Contents/MacOS/msks       → ../Resources/Python/bin/python3.14
 *   Contents/Resources/bin/…  → ../Python/bin/python3.14
 */
static char exe_dir[4096];
static char python_path[4096];

static void die(const char *what) {
    fprintf(stderr, "msks: %s (%s)\n", what, strerror(errno));
    exit(70);
}

int main(int argc, char **argv) {
    uint32_t size = sizeof(exe_dir);
    if (_NSGetExecutablePath(exe_dir, &size) != 0)
        die("the launcher path is too long");
    /* dirname() may write into its argument: copy first,
     * and terminate the copy by hand — strncpy leaves the
     * exact-size edge (a 4095-char path) unterminated. */
    char exe_dir_copy[sizeof(exe_dir)];
    strncpy(exe_dir_copy, exe_dir, sizeof(exe_dir_copy) - 1);
    exe_dir_copy[sizeof(exe_dir_copy) - 1] = '\0';
    char *stub_dir = dirname(exe_dir_copy);

    /* The scrubbed variables: a session's PYTHONHOME/PYTHONPATH
     * point at some other installation and would break the
     * bundled one; the Qt platform override belongs to shell
     * debugging, not a double-click. */
    unsetenv("PYTHONHOME");
    unsetenv("PYTHONPATH");
    unsetenv("QT_QPA_PLATFORM");
    unsetenv("QT_QPA_PLATFORM_PLUGIN_PATH");
    unsetenv("QT_PLUGIN_PATH");

    /* No user site-packages: ~/.local must not leak into the
     * frozen set, and the user's pyghostty/PySide6 there would
     * shadow the bundled ones. */
    setenv("PYTHONNOUSERSITE", "1", 1);

    /* The bundle is sealed by its signature, and Python's
     * __pycache__ writes would mutate the sealed tree (the
     * build ships the .pyc through compileall). A cache the
     * runtime must not write is the price of the seal. */
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);

    /* The interpreter's path is derived from the stub's own
     * directory (the layouts above) before the argv is built,
     * so argv[0] can carry it. */
#if defined(MSKS_MODE_GUI)
    snprintf(python_path, sizeof(python_path),
             "%s/../Resources/Python/bin/python3.14", stub_dir);
#elif defined(MSKS_MODE_CLI) || defined(MSKS_MODE_TERMPOPUP)
    snprintf(python_path, sizeof(python_path),
             "%s/../Python/bin/python3.14", stub_dir);
#endif

    /* The arguments the interpreter receives: python -m MODULE
     * [SUBCOMMAND] <the caller's arguments>. argv[0] is the
     * interpreter's own path, because Python resolves
     * sys.executable from it (#1496): every client child the
     * app spawns (a shell window, the ssh forward, the consent
     * decider) re-invokes the client as `<sys.executable> -m
     * msks.client.cli …`, and a stub path here made those
     * children exec this stub again, whose default branch
     * prepends its own module — the CLI answered `msks: No such
     * option: -m` and no shell opened. Python replaces
     * sys.argv[0] for -m itself, and the app's identity is
     * untouched: AppKit's bundle association follows the
     * process LaunchServices started, and the interpreter's
     * path — the argv[0] the exec carries — stays inside the
     * .app tree, so a mainBundle lookup by argv[0]'s
     * ancestors still resolves to this bundle. */
    char *new_argv[argc + 6];
    int n = 0;
    int first = 1;

    new_argv[n++] = python_path;
    new_argv[n++] = "-m";
#if defined(MSKS_MODE_GUI)
    /* --cli as the first argument: the plain CLI, no default
     * subcommand, everything after it passes through.
     * --start-vm as the first argument: the login arm (#1459)
     * — the LaunchAgent's open hands the app that word, and
     * the arm runs the bundled limactl start headless and
     * exits, never a window. */
    if (argc > 1 && strcmp(argv[1], "--cli") == 0) {
        new_argv[n++] = "msks.client.cli";
        first = 2;
    } else if (argc > 1 && strcmp(argv[1], "--start-vm") == 0) {
        new_argv[n++] = "msks.client.hostsetup_macos.startvm";
        first = 2;
    } else if (argc > 1 && strcmp(argv[1], "--version") == 0) {
        /* --version passes through to the CLI itself (first
         * stays 1, so argv[1] and everything after it rides
         * the passthrough loop below) — the CLI's root callback
         * answers the flag offline, no window, no daemon. */
        new_argv[n++] = "msks.client.cli";
    } else {
        new_argv[n++] = "msks.client.cli";
        new_argv[n++] = "gui";
    }
#elif defined(MSKS_MODE_CLI)
    new_argv[n++] = "msks.client.cli";
#elif defined(MSKS_MODE_TERMPOPUP)
    new_argv[n++] = "msks.client.term_popup";
#else
#error "compile with one of MSKS_MODE_GUI, MSKS_MODE_CLI, MSKS_MODE_TERMPOPUP"
#endif

    for (int i = first; i < argc; i++)
        new_argv[n++] = argv[i];
    new_argv[n] = NULL;

    execve(python_path, new_argv, environ);
    die("the bundled interpreter could not start");
}
