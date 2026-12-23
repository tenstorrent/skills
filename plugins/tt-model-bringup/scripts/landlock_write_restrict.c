#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <linux/landlock.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#ifndef LANDLOCK_ACCESS_FS_REFER
#define LANDLOCK_ACCESS_FS_REFER (1ULL << 13)
#endif
#ifndef LANDLOCK_ACCESS_FS_TRUNCATE
#define LANDLOCK_ACCESS_FS_TRUNCATE (1ULL << 14)
#endif

static int landlock_create_ruleset(const struct landlock_ruleset_attr *attr, size_t size, uint32_t flags) {
    return syscall(SYS_landlock_create_ruleset, attr, size, flags);
}

static int landlock_add_rule(
    int ruleset_fd, enum landlock_rule_type type, const void *attr, uint32_t flags) {
    return syscall(SYS_landlock_add_rule, ruleset_fd, type, attr, flags);
}

static int landlock_restrict_self(int ruleset_fd, uint32_t flags) {
    return syscall(SYS_landlock_restrict_self, ruleset_fd, flags);
}

static void fail(const char *message) {
    perror(message);
    exit(EXIT_FAILURE);
}

static uint64_t write_access_for_abi(int abi) {
    uint64_t access = LANDLOCK_ACCESS_FS_WRITE_FILE |
                      LANDLOCK_ACCESS_FS_REMOVE_DIR |
                      LANDLOCK_ACCESS_FS_REMOVE_FILE |
                      LANDLOCK_ACCESS_FS_MAKE_CHAR |
                      LANDLOCK_ACCESS_FS_MAKE_DIR |
                      LANDLOCK_ACCESS_FS_MAKE_REG |
                      LANDLOCK_ACCESS_FS_MAKE_SOCK |
                      LANDLOCK_ACCESS_FS_MAKE_FIFO |
                      LANDLOCK_ACCESS_FS_MAKE_BLOCK |
                      LANDLOCK_ACCESS_FS_MAKE_SYM;

    if (abi >= 2) {
        access |= LANDLOCK_ACCESS_FS_REFER;
    }
    if (abi >= 3) {
        access |= LANDLOCK_ACCESS_FS_TRUNCATE;
    }
    return access;
}

int main(int argc, char **argv) {
    int separator = -1;
    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--") == 0) {
            separator = i;
            break;
        }
        if (strcmp(argv[i], "--allow") != 0 || i + 1 >= argc) {
            fprintf(stderr, "usage: %s --allow PATH [--allow PATH ...] -- COMMAND [ARG ...]\n", argv[0]);
            return EXIT_FAILURE;
        }
        ++i;
    }
    if (separator < 3 || separator + 1 >= argc) {
        fprintf(stderr, "usage: %s --allow PATH [--allow PATH ...] -- COMMAND [ARG ...]\n", argv[0]);
        return EXIT_FAILURE;
    }

    int abi = landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
    if (abi < 1) {
        fail("landlock ABI query");
    }
    uint64_t write_access = write_access_for_abi(abi);
    struct landlock_ruleset_attr ruleset_attr = {.handled_access_fs = write_access};
    int ruleset_fd = landlock_create_ruleset(&ruleset_attr, sizeof(ruleset_attr), 0);
    if (ruleset_fd < 0) {
        fail("landlock ruleset creation");
    }

    for (int i = 1; i < separator; i += 2) {
        const char *path = argv[i + 1];
        int path_fd = open(path, O_PATH | O_CLOEXEC);
        if (path_fd < 0) {
            fprintf(stderr, "cannot open Landlock allow path %s: %s\n", path, strerror(errno));
            return EXIT_FAILURE;
        }
        struct stat path_stat;
        if (fstat(path_fd, &path_stat) < 0) {
            fail("fstat Landlock allow path");
        }
        uint64_t allowed_access = write_access;
        if (!S_ISDIR(path_stat.st_mode)) {
            allowed_access = LANDLOCK_ACCESS_FS_WRITE_FILE;
        }
        struct landlock_path_beneath_attr rule = {
            .allowed_access = allowed_access,
            .parent_fd = path_fd,
        };
        if (landlock_add_rule(ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, &rule, 0) < 0) {
            fprintf(stderr, "cannot add Landlock allow path %s: %s\n", path, strerror(errno));
            return EXIT_FAILURE;
        }
        close(path_fd);
    }

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0) {
        fail("PR_SET_NO_NEW_PRIVS");
    }
    if (landlock_restrict_self(ruleset_fd, 0) < 0) {
        fail("landlock_restrict_self");
    }
    close(ruleset_fd);

    execvp(argv[separator + 1], &argv[separator + 1]);
    fail("execvp");
}
