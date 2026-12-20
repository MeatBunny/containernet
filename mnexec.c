/* mnexec: execution utility for mininet
 *
 * Starts up programs and does things that are slow or
 * difficult in Python, including:
 *
 *  - closing all file descriptors except stdin/out/error
 *  - detaching from a controlling tty using setsid
 *  - running in network and mount namespaces
 *  - running in PID, UTS and IPC namespaces, with a fork
 *  - printing out the pid of a process so we can identify it later
 *  - attaching to a namespace and cgroup
 *
 * Partially based on public domain setsid(1)
*/

#define _GNU_SOURCE
#include <stdio.h>
#include <linux/magic.h>
#include <linux/openat2.h>
#include <linux/sched.h>
#include <unistd.h>
#include <limits.h>
#include <syscall.h>
#include <fcntl.h>
#include <stdlib.h>
#include <sched.h>
#include <sys/vfs.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <signal.h>
#include <string.h>
#include <errno.h>

#if !defined(VERSION)
#define VERSION "(devel)"
#endif

void usage(char *name)
{
    printf("Execution utility for Mininet\n\n"
           "Usage: %s [-cdnp] [-i name] [-a pid] [-g group] cmd args...\n\n"
           "Options:\n"
           "  -c: close all file descriptors except stdin/out/error\n"
           "  -d: detach from tty by calling setsid()\n"
           "  -n: run in new network and mount namespaces\n"
           "  -p: print ^A + pid\n"
           "  -i name: after -n, also new PID, UTS and IPC namespaces: host\n"
           "     name name, cmd runs as PID 1 in a new session with a new\n"
           "     /proc and /dev/mqueue; print ^A + its pid outside; this\n"
           "     process waits for it\n"
           "  -a pid: attach to pid's network and mount namespaces, and to\n"
           "     its PID, UTS and IPC namespaces if its PID namespace is not\n"
           "     ours\n"
           "  -g group: join a cgroup v2 path relative to /sys/fs/cgroup,\n"
           "     before -n, -i or -a changes namespaces\n"
           "  -v: print version\n",
           name);
}


int setns(int fd, int nstype)
{
    return syscall(__NR_setns, fd, nstype);
}

/* Signals that a waiting parent passes on to its child */
static const int fwdsigs[] = { SIGHUP, SIGINT, SIGQUIT, SIGTERM,
                               SIGUSR1, SIGUSR2 };
#define NFWD (sizeof(fwdsigs) / sizeof(fwdsigs[0]))
static pid_t child;

/* A signal of the terminal, such as Ctrl-C, reaches the child too while
   it is in our process group: then pass on only a signal that a process
   sent (si_code <= 0), as sudo does. The child of -i leads a session of
   its own and gets no signal of our terminal. */
static void forward(int sig, siginfo_t *info, void *ctx)
{
    (void)ctx;
    if (child > 0 && (info->si_code <= 0 || getpgid(child) != getpgrp()))
        kill(child, sig);
}

/* Fork into the PID namespace that the last unshare() or setns() chose.
   The child returns and goes on. The parent
   passes signals on, waits, and ends as the child ended. */
void forkchild(void)
{
    sigset_t set, old;
    struct sigaction sa, oldsa[NFWD];
    int status, sig, parent[2];
    char byte;
    unsigned i;

    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = forward;
    sa.sa_flags = SA_SIGINFO;
    sigemptyset(&set);
    for (i = 0; i < NFWD; i++)
        sigaddset(&set, fwdsigs[i]);
    /* A signal before the parent knows the child waits until it knows */
    if (sigprocmask(SIG_BLOCK, &set, &old) == -1) {
        perror("sigprocmask");
        exit(1);
    }
    for (i = 0; i < NFWD; i++) {
        sigaction(fwdsigs[i], NULL, &oldsa[i]);
        /* A signal that our caller ignores, as nohup does, stays
           ignored, here and in the child */
        if (oldsa[i].sa_handler == SIG_IGN)
            continue;
        sigaction(fwdsigs[i], &sa, NULL);
    }
    if (pipe2(parent, O_CLOEXEC | O_NONBLOCK) == -1) {
        perror("pipe2");
        exit(1);
    }
    child = fork();
    if (child == -1) {
        perror("fork");
        exit(1);
    }
    if (child == 0) {
        close(parent[1]);
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) == -1) {
            perror("PR_SET_PDEATHSIG");
            _exit(1);
        }
        /* EOF catches a parent that died before prctl(). Its PID is
           invisible here, so getppid() cannot distinguish that case. */
        if (read(parent[0], &byte, 1) != -1 || errno != EAGAIN)
            _exit(1);
        close(parent[0]);
        for (i = 0; i < NFWD; i++)
            sigaction(fwdsigs[i], &oldsa[i], NULL);
        sigprocmask(SIG_SETMASK, &old, NULL);
        return;
    }
    close(parent[0]);
    sigprocmask(SIG_SETMASK, &old, NULL);
    while (waitpid(child, &status, 0) == -1)
        if (errno != EINTR) {
            perror("waitpid");
            exit(1);
        }
    if (WIFEXITED(status))
        exit(WEXITSTATUS(status));
    sig = WTERMSIG(status);
    sa.sa_handler = SIG_DFL;
    sa.sa_flags = 0;
    sigaction(sig, &sa, NULL);
    kill(getpid(), sig);
    exit(128 + sig);
}

/* Open the namespace nsname of pid */
int nsopen(int pid, char *nsname)
{
    char path[PATH_MAX];
    snprintf(path, PATH_MAX, "/proc/%d/ns/%s", pid, nsname);
    return open(path, O_RDONLY|O_CLOEXEC);
}

/* Join before changing mount or PID namespaces. Forks inherit the group. */
void cgroup(const char *group)
{
    char path[PATH_MAX];
    const char *part = group;
    struct statfs fs;
    struct open_how how = {
        .flags = O_WRONLY | O_CLOEXEC,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV
    };
    int root, fd;

    for (;;) {
        size_t n = strspn(part, "abcdefghijklmnopqrstuvwxyz"
                               "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-");
        if (!n || n > NAME_MAX || (n == 1 && part[0] == '.') ||
            (n == 2 && !strncmp(part, "..", 2)) ||
            (part[n] && part[n] != '/')) {
            fprintf(stderr, "invalid cgroup path: %s\n", group);
            exit(1);
        }
        if (!part[n])
            break;
        part += n + 1;
    }
    if (snprintf(path, sizeof(path), "%s/cgroup.procs", group) >= PATH_MAX) {
        errno = ENAMETOOLONG;
        goto fail;
    }
    root = open("/sys/fs/cgroup", O_DIRECTORY | O_CLOEXEC);
    if (root < 0 || fstatfs(root, &fs) < 0)
        goto fail;
    if (fs.f_type != CGROUP2_SUPER_MAGIC) {
        fprintf(stderr, "cgroup v2 required at /sys/fs/cgroup\n");
        exit(1);
    }
    fd = syscall(SYS_openat2, root, path, &how, sizeof(how));
    /* Zero names the writing process in cgroup.procs. */
    if (fd < 0 || write(fd, "0", 1) != 1)
        goto fail;
    close(fd);
    close(root);
    return;

fail:
    fprintf(stderr, "could not add to cgroup %s: %s\n", group, strerror(errno));
    exit(1);
}

int main(int argc, char *argv[])
{
    int c;
    int fd;
    char path[PATH_MAX];
    int nsid, mntns, utsns, ipcns, pidns;
    int pid;
    int netns = 0;
    struct stat ours, theirs, mq;
    char self[32];
    char *cwd = get_current_dir_name();

    while ((c = getopt(argc, argv, "+cdnpi:a:g:vh")) != -1)
        switch(c) {
        case 'c':
            /* close file descriptors except stdin/out/error */
            if (close_range(3, UINT_MAX, 0) == -1)
                for (fd = getdtablesize(); fd > 2; fd--)
                    close(fd);
            break;
        case 'd':
            /* detach from tty */
            if (getpgrp() == getpid()) {
                switch(fork()) {
                    case -1:
                        perror("fork");
                        return 1;
                    case 0:     /* child */
                        break;
                    default:    /* parent */
                        return 0;
                }
            }
            setsid();
            break;
        case 'n':
            /* run in network and mount namespaces */
            if (unshare(CLONE_NEWNET|CLONE_NEWNS) == -1) {
                perror("unshare");
                return 1;
            }

            /* Mark our whole hierarchy recursively as private, so that our
             * mounts do not propagate to other processes.
             */

            if (mount("none", "/", NULL, MS_REC|MS_PRIVATE, NULL) == -1) {
                perror("remount");
                return 1;
            }

            /* mount sysfs to pick up the new network namespace */
            if (mount("sysfs", "/sys", "sysfs", MS_MGC_VAL, NULL) == -1) {
                perror("mount");
                return 1;
            }
            netns = 1;
            break;
        case 'i':
            /* new PID, UTS and IPC namespaces; the new /proc needs the
               private mounts of -n */
            if (!netns) {
                fprintf(stderr, "-i needs -n before it\n");
                return 1;
            }
            if (unshare(CLONE_NEWPID|CLONE_NEWUTS|CLONE_NEWIPC) == -1) {
                perror("unshare");
                return 1;
            }
            if (sethostname(optarg, strlen(optarg)) == -1) {
                perror("sethostname");
                return 1;
            }
            forkchild();
            /* We are PID 1: lead a session, as the shell of a node
               without -i does with -d */
            setsid();
            /* Our pid outside, from the /proc of the machine */
            memset(self, 0, sizeof(self));
            if (readlink("/proc/self", self, sizeof(self) - 1) == -1) {
                perror("/proc/self");
                return 1;
            }
            printf("\001%s\n", self);
            fflush(stdout);
            if (mount("proc", "/proc", "proc",
                      MS_NOSUID|MS_NODEV|MS_NOEXEC, NULL) == -1) {
                perror("mount /proc");
                return 1;
            }
            /* The POSIX message queues of the new IPC namespace */
            if (stat("/dev/mqueue", &mq) == 0 && S_ISDIR(mq.st_mode) &&
                mount("mqueue", "/dev/mqueue", "mqueue",
                      MS_NOSUID|MS_NODEV|MS_NOEXEC, NULL) == -1) {
                perror("mount /dev/mqueue");
                return 1;
            }
            break;
        case 'p':
            /* print pid */
            printf("\001%d\n", getpid());
            fflush(stdout);
            break;
        case 'a':
            /* Attach to pid's network namespace and mount namespace */
            pid = atoi(optarg);
            /* Open each namespace first: the mount namespace of pid
               can have another /proc */
            mntns = nsopen(pid, "mnt");
            utsns = nsopen(pid, "uts");
            ipcns = nsopen(pid, "ipc");
            pidns = nsopen(pid, "pid");
            nsid = nsopen(pid, "net");
            if (nsid < 0) {
                sprintf(path, "/proc/%d/ns/net", pid);
                perror(path);
                return 1;
            }
            if (setns(nsid, 0) != 0) {
                perror("setns");
                return 1;
            }
            /* The PID, UTS and IPC namespaces of pid, if pid has its own
               PID namespace (-i) */
            if (pidns >= 0 && fstat(pidns, &theirs) == 0 &&
                stat("/proc/self/ns/pid", &ours) == 0 &&
                (theirs.st_ino != ours.st_ino ||
                 theirs.st_dev != ours.st_dev)) {
                if (setns(utsns, CLONE_NEWUTS) != 0 ||
                    setns(ipcns, CLONE_NEWIPC) != 0 ||
                    setns(pidns, CLONE_NEWPID) != 0) {
                    perror("setns");
                    return 1;
                }
                forkchild();
            }
            /* Plan A: call setns() to attach to mount namespace */
            if (mntns < 0 || setns(mntns, 0) != 0) {
                /* Plan B: chroot/chdir into pid's root file system */
                sprintf(path, "/proc/%d/root", pid);
                if (chroot(path) < 0) {
                    perror(path);
                    return 1;
                }
            }
            /* chdir to correct working directory */
            if (chdir(cwd) != 0) {
                perror(cwd);
                return 1;
            }
            break;
        case 'g':
            /* Attach to cgroup */
            cgroup(optarg);
            break;
        case 'v':
            printf("%s\n", VERSION);
            exit(0);
        case 'h':
            usage(argv[0]);
            exit(0);
        default:
            usage(argv[0]);
            exit(1);
        }

    if (optind < argc) {
        execvp(argv[optind], &argv[optind]);
        perror(argv[optind]);
        return 1;
    }

    usage(argv[0]);

    return 0;
}
