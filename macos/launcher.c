// ABOUTME: The Swarm Agents.app launcher that launchd runs. It starts the control plane as its child so
// ABOUTME: macOS privacy grants made to the app cover every agent, and keeps the Mac awake.
//
// macOS attributes privacy permissions (Full Disk Access, Accessibility, Screen Recording,
// Automation, ...) to the "responsible" process: the one launchd started. Children inherit it.
// So this binary must stay alive as the parent rather than exec() into Python, and it must not
// change between installs, because an ad-hoc signed binary's grants are tied to its exact hash.

#include <IOKit/pwr_mgt/IOPMLib.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static pid_t child = 0;

static void forward(int sig) {
  if (child > 0) kill(child, sig);
}

int main(int argc, char *argv[]) {
  if (argc < 2) {
    // Opened by hand (Finder, Dock, Spotlight): there is no window, so show the dashboard's
    // System access page, where the permissions this app needs are checked and granted.
    char *open_args[] = {"/usr/bin/open", "http://127.0.0.1:8710/#/system", NULL};
    pid_t opener = 0;
    if (posix_spawn(&opener, open_args[0], NULL, NULL, open_args, environ) == 0) {
      waitpid(opener, NULL, 0);
    }
    return 0;
  }
  // Agents work around the clock: no idle system sleep while Swarm runs (the display may sleep).
  IOPMAssertionID awake = 0;
  IOPMAssertionCreateWithName(kIOPMAssertionTypePreventUserIdleSystemSleep, kIOPMAssertionLevelOn,
                              CFSTR("Swarm agents are working"), &awake);

  signal(SIGTERM, forward);
  signal(SIGINT, forward);
  signal(SIGHUP, forward);
  if (posix_spawn(&child, argv[1], NULL, NULL, &argv[1], environ) != 0) {
    perror("swarm launcher: spawn");
    return 71;
  }
  int status = 0;
  while (waitpid(child, &status, 0) < 0) {
    // interrupted by a forwarded signal; keep waiting for the child to exit
  }
  if (awake) IOPMAssertionRelease(awake);
  if (WIFEXITED(status)) return WEXITSTATUS(status);
  return 128 + WTERMSIG(status);
}
