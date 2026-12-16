/* A multi-threaded SHA256d nonce search for the regtest tests, where a block can need
 * difficulty 1 (about 4.3 billion hashes): too many for Python.
 *
 *   cc -O3 -pthread -o grind grind.c -lcrypto
 *   grind HEADER76_HEX TARGET_HEX [THREADS]
 *
 * HEADER76_HEX is the header without its nonce, as serialised. TARGET_HEX is the 256-bit target,
 * big-endian. Prints the first nonce found (as the 4 header bytes, hex) or "none" once all 2^32
 * nonces are tried. */
#include <openssl/sha.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static unsigned char header[80];
static unsigned char target[32]; /* big-endian */
static SHA256_CTX mid;            /* after the first 64 bytes */
static atomic_int found;
static atomic_uint answer;
static int threads;

static int hex(const char *s, unsigned char *out, size_t n) {
    if (strlen(s) != 2 * n) return -1;
    for (size_t i = 0; i < n; i++) {
        unsigned v;
        if (sscanf(s + 2 * i, "%2x", &v) != 1) return -1;
        out[i] = (unsigned char)v;
    }
    return 0;
}

/* The hash is a little-endian number; the target is big-endian */
static int meets(const unsigned char *h) {
    for (int i = 0; i < 32; i++) {
        unsigned char a = h[31 - i], b = target[i];
        if (a != b) return a < b;
    }
    return 1;
}

static void *work(void *arg) {
    uint32_t n = (uint32_t)(uintptr_t)arg;
    unsigned char tail[16], first[32], second[32];
    memcpy(tail, header + 64, 12);
    for (;;) {
        if (atomic_load_explicit(&found, memory_order_relaxed)) return NULL;
        memcpy(tail + 12, &n, 4); /* little-endian on x86 and arm64 */
        SHA256_CTX c = mid;
        SHA256_Update(&c, tail, 16);
        SHA256_Final(first, &c);
        /* Not SHA256(): in OpenSSL 3 it looks the digest up under a global lock on each call */
        SHA256_Init(&c);
        SHA256_Update(&c, first, 32);
        SHA256_Final(second, &c);
        if (meets(second)) {
            if (!atomic_exchange(&found, 1)) atomic_store(&answer, n);
            return NULL;
        }
        uint32_t next = n + (uint32_t)threads;
        if (next < n) return NULL; /* wrapped: this thread's share is done */
        n = next;
    }
}

int main(int argc, char **argv) {
    if (argc < 3 || hex(argv[1], header, 76) || hex(argv[2], target, 32)) {
        fprintf(stderr, "usage: grind HEADER76_HEX TARGET_HEX [THREADS]\n");
        return 2;
    }
    threads = argc > 3 ? atoi(argv[3]) : 8;
    if (threads < 1 || threads > 256) threads = 8;
    SHA256_Init(&mid);
    SHA256_Update(&mid, header, 64);
    pthread_t t[256];
    for (int i = 0; i < threads; i++) pthread_create(&t[i], NULL, work, (void *)(uintptr_t)i);
    for (int i = 0; i < threads; i++) pthread_join(t[i], NULL);
    if (!atomic_load(&found)) {
        puts("none");
        return 1;
    }
    uint32_t n = atomic_load(&answer);
    printf("%02x%02x%02x%02x\n", n & 0xff, (n >> 8) & 0xff, (n >> 16) & 0xff, n >> 24);
    return 0;
}
