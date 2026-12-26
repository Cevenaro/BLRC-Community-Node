/* libjuice STUN/TURN child. A crash here does not take down BLR.exe.
 * stdout is one JSON object per line. stdin lines are: add <user> <pass> <quota> <lifetime_ms>
 *
 * libjuice 1.7.6 API boundary:
 * - Only exposes juice_server_add_credentials(server, &cred, lifetime_ms).
 * - lifetime_ms == 0 means NEVER EXPIRE in libjuice 1.7.6; therefore lifetime_ms < 1000 is strictly rejected.
 * - No public credential-removal or per-allocation bandwidth-cap API exists in libjuice 1.7.6; abuse is bounded
 *   via strict quota clamping (1..4), hard lifetime cap (<= 300000 ms), and server max_allocations / max_peers caps.
 */
#include <juice/juice.h>

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define TURN_MIN_QUOTA 1
#define TURN_MAX_QUOTA 4
#define TURN_MIN_LIFETIME_MS 1000UL
#define TURN_MAX_LIFETIME_MS 300000UL
#define TURN_MIN_ALLOCATIONS 1
#define TURN_MAX_ALLOCATIONS 256
#define TURN_MIN_PEERS 1
#define TURN_MAX_PEERS 64

static void secure_zero(void *ptr, size_t len) {
    volatile unsigned char *p = (volatile unsigned char *)ptr;
    while (len--) {
        *p++ = 0;
    }
}

static int clamp_int(int val, int lo, int hi) {
    if (val < lo) return lo;
    if (val > hi) return hi;
    return val;
}

static int bad_token(const char *text) {
    size_t n;
    if (!text || !text[0]) {
        return 1;
    }
    n = strlen(text);
    if (n > 64) {
        return 1;
    }
    for (; *text; text++) {
        char c = *text;
        int ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9');
        if (!ok) {
            return 1;
        }
    }
    return 0;
}

int main(int argc, char **argv) {
    juice_server_config_t config;
    juice_server_t *server;
    uint16_t bound;
    char line[512];

    if (argc < 8) {
        fprintf(stderr, "usage: turn-child bind port external relay_begin relay_end max_allocations max_peers\n");
        return 2;
    }
    memset(&config, 0, sizeof(config));
    config.bind_address = argv[1];
    config.port = (uint16_t)atoi(argv[2]);
    config.external_address = argv[3][0] ? argv[3] : NULL;
    config.relay_port_range_begin = (uint16_t)atoi(argv[4]);
    config.relay_port_range_end = (uint16_t)atoi(argv[5]);
    config.max_allocations = clamp_int(atoi(argv[6]), TURN_MIN_ALLOCATIONS, TURN_MAX_ALLOCATIONS);
    config.max_peers = clamp_int(atoi(argv[7]), TURN_MIN_PEERS, TURN_MAX_PEERS);
    config.realm = "blr";
    juice_set_log_level(JUICE_LOG_LEVEL_WARN);
    server = juice_server_create(&config);
    if (!server) {
        printf("{\"type\":\"error\",\"error\":\"juice_server_create failed\"}\n");
        fflush(stdout);
        return 1;
    }
    bound = juice_server_get_port(server);
    printf("{\"type\":\"ready\",\"port\":%u}\n", (unsigned)bound);
    fflush(stdout);
    while (fgets(line, sizeof(line), stdin)) {
        char user[80], pass[80];
        int quota = 0;
        unsigned long lifetime = 0;
        juice_server_credentials_t cred;
        int n = sscanf(line, "add %79s %79s %d %lu", user, pass, &quota, &lifetime);
        if (n != 4 || bad_token(user) || bad_token(pass) || quota < TURN_MIN_QUOTA || lifetime < TURN_MIN_LIFETIME_MS) {
            secure_zero(pass, sizeof(pass));
            secure_zero(line, sizeof(line));
            printf("{\"type\":\"error\",\"error\":\"bad add\"}\n");
            fflush(stdout);
            continue;
        }
        if (quota > TURN_MAX_QUOTA) {
            quota = TURN_MAX_QUOTA;
        }
        if (lifetime > TURN_MAX_LIFETIME_MS) {
            lifetime = TURN_MAX_LIFETIME_MS;
        }
        memset(&cred, 0, sizeof(cred));
        cred.username = user;
        cred.password = pass;
        cred.allocations_quota = quota;
        if (juice_server_add_credentials(server, &cred, lifetime) != 0) {
            secure_zero(pass, sizeof(pass));
            secure_zero(line, sizeof(line));
            printf("{\"type\":\"error\",\"error\":\"add_credentials failed\"}\n");
            fflush(stdout);
            continue;
        }
        secure_zero(pass, sizeof(pass));
        secure_zero(line, sizeof(line));
        printf("{\"type\":\"ok\"}\n");
        fflush(stdout);
    }
    juice_server_destroy(server);
    return 0;
}
