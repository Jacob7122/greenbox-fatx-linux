/* fatxcheck: strict, read-only FATX validator, written from the format description alone so
 * that it shares no assumptions with the Python engine.
 *
 *   fatxcheck IMAGE                 whole disk, or a lone partition image
 *   fatxcheck IMAGE OFFSET SIZE     one partition at a byte offset
 *
 * Only regular files are opened. Tab separated output:
 *   V part cluster_size fat_bits total_clusters free_clusters bad_clusters
 *   D part path attr modified
 *   F part path attr modified size crc32-adler32 fragments
 *   N part text                     a remark, not a problem
 *   P part CLASS text               a problem
 * Exit: 0 clean, 1 any problem, 2 usage or I/O error.
 *
 * LEAK (allocated, unreferenced) and LONG (chain longer than the file needs)
 * waste space only; every other class means damaged or malformed metadata.
 */
#define _GNU_SOURCE
#define _FILE_OFFSET_BITS 64
#include <fcntl.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;

#define LBA28_END (0x0FFFFFFFULL * 512)
#define F_START 0x1DD156000ULL
#define MAX_PATH_LEN 65536
#define MAX_SHOWN 50

static const u8 *img;
static u64 img_size;
static u64 problems;
static const char *part = "-";

static u32 le16(const u8 *p) { return p[0] | (u32)p[1] << 8; }
static u32 le32(const u8 *p) { return le16(p) | le16(p + 2) << 16; }

static void die(const char *msg)
{
    fprintf(stderr, "fatxcheck: %s\n", msg);
    exit(2);
}

static void *xrealloc(void *p, size_t n)
{
    p = realloc(p, n ? n : 1);
    if (!p)
        die("out of memory");
    return p;
}

__attribute__((format(printf, 2, 3)))
static void problem(const char *cls, const char *fmt, ...)
{
    char buf[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    for (char *c = buf; *c; c++)
        if ((u8)*c < 0x20 || (u8)*c >= 0x7F)
            *c = '?';
    printf("P\t%s\t%s\t%s\n", part, cls, buf);
    problems++;
}

/* ---- content hash: crc32 and adler32, both also in Python's zlib ---- */
static u32 crc_table[256];

static void crc_init(void)
{
    for (u32 i = 0; i < 256; i++) {
        u32 c = i;
        for (int k = 0; k < 8; k++)
            c = c & 1 ? 0xEDB88320u ^ c >> 1 : c >> 1;
        crc_table[i] = c;
    }
}

struct hash { u32 crc, a, b; };

static void hash_add(struct hash *h, const u8 *p, u64 n)
{
    while (n) {
        u64 step = n < 5552 ? n : 5552;
        n -= step;
        while (step--) {
            h->crc = crc_table[(h->crc ^ *p) & 0xFF] ^ h->crc >> 8;
            h->a += *p++;
            h->b += h->a;
        }
        h->a %= 65521;
        h->b %= 65521;
    }
}

/* ---- one volume ---- */
struct vol {
    const u8 *base, *fat, *data;
    u64 bpc, entries, clusters, fat_bytes;
    int wide;
    u8 *used;
};

struct item { char *path; char *line; };
static struct item *items;
static size_t nitems, cap_items;

struct pending { u32 first; char *path; };
static struct pending *stack;
static size_t nstack, cap_stack;

static u32 fat_get(const struct vol *v, u64 n)
{
    if (v->wide)
        return le32(v->fat + n * 4);
    u32 e = le16(v->fat + n * 2);
    return e >= 0xFFF0 ? e | 0xFFFF0000u : e;  /* widen the reserved range */
}
#define E_BAD 0xFFFFFFF7u
#define E_END 0xFFFFFFF8u

/* Claim the chain at `first`. Returns its clusters (malloc'd), count in *n,
 * *ok = 0 when it is broken. */
static u32 *claim(struct vol *v, u32 first, const char *path, u64 *n, int *ok)
{
    u32 *list = NULL, c = first;
    u64 cap = 0;
    *n = 0;
    *ok = 1;
    for (;;) {
        if (c < 1 || c > v->clusters) {
            problem("CHAIN", "%s: chain reaches invalid cluster 0x%x after %llu clusters",
                    path, c, (unsigned long long)*n);
            *ok = 0;
            break;
        }
        if (v->used[c]) {
            problem("CROSS", "%s: cluster %u is already in use", path, c);
            *ok = 0;
            break;
        }
        v->used[c] = 1;
        if (*n == cap)
            list = xrealloc(list, (cap = cap ? cap * 2 : 16) * sizeof *list);
        list[(*n)++] = c;
        u32 next = fat_get(v, c);
        if (next >= E_END)
            break;
        if (next == 0 || next == E_BAD) {
            problem("CHAIN", "%s: cluster %u is marked %s", path, c, next ? "bad" : "free");
            *ok = 0;
            break;
        }
        c = next;
    }
    return list;
}

static const u8 *cluster_ptr(const struct vol *v, u32 c)
{
    return v->data + (u64)(c - 1) * v->bpc;
}

static void add_item(char *path, char *line)
{
    if (nitems == cap_items)
        items = xrealloc(items, (cap_items = cap_items ? cap_items * 2 : 64) * sizeof *items);
    items[nitems++] = (struct item){path, line};
}

static void check_stamp(const char *path, const char *which, const u8 *p)
{
    static const u8 mdays[] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    u32 t = le16(p), d = le16(p + 2);
    if (!t && !d)
        return;
    u32 day = d & 31, mon = d >> 5 & 15, year = 2000 + (d >> 9);
    u32 max = mon >= 1 && mon <= 12 ? mdays[mon - 1] : 0;
    if (mon == 2 && year % 4 == 0 && year != 2100)
        max = 29;
    if ((t & 31) > 29 || (t >> 5 & 63) > 59 || t >> 11 > 23 || day < 1 || day > max)
        problem("DATE", "%s: invalid %s time %04x %04x", path, which, t, d);
}

static int cmp_name(const void *a, const void *b)
{
    return strcasecmp(*(char *const *)a, *(char *const *)b);
}

static int cmp_item(const void *a, const void *b)
{
    return strcmp(((const struct item *)a)->path, ((const struct item *)b)->path);
}

static void one_dirent(struct vol *v, const u8 *d, const char *dir, char ***names, size_t *nn)
{
    u32 len = d[0], attr = d[1], first = le32(d + 44), size = le32(d + 48);
    if (len > 42) {
        problem("DIRENT", "%s/: entry with name length %u", dir, len);
        return;
    }
    char name[43];
    memcpy(name, d + 2, len);
    name[len] = 0;
    int bad = 0;
    for (u32 i = 0; i < len; i++)
        if (d[2 + i] < 0x20 || d[2 + i] >= 0x7F || strchr("<>=?:;\"*+,/\\|", d[2 + i])) {
            name[i] = '?';
            bad = 1;
        }
    size_t plen = strlen(dir) + len + 2;
    char *path = xrealloc(NULL, plen);
    snprintf(path, plen, "%s/%s", dir, name);
    if (bad || !strcmp(name, ".") || !strcmp(name, ".."))
        problem("NAME", "%s: forbidden name", path);
    for (u32 i = len; i < 42; i++)
        if (d[2 + i] != 0xFF) {
            problem("PAD", "%s: name is not padded with FF", path);
            break;
        }
    if (attr & ~0x37u)
        problem("ATTR", "%s: unknown attribute bits %02x", path, attr);
    check_stamp(path, "modified", d + 52);
    check_stamp(path, "created", d + 56);
    check_stamp(path, "accessed", d + 60);

    *names = xrealloc(*names, (*nn + 1) * sizeof **names);
    (*names)[(*nn)++] = strdup(name);

    u32 t = le16(d + 52), dt = le16(d + 54);
    char stamp[48];
    snprintf(stamp, sizeof stamp, "%04u-%02u-%02u %02u:%02u:%02u", 2000 + (dt >> 9),
             dt >> 5 & 15, dt & 31, t >> 11, t >> 5 & 63, (t & 31) * 2);
    char *line = NULL;

    if (attr & 0x10) {
        if (size)
            problem("SIZE", "%s: directory with size %u", path, size);
        if (asprintf(&line, "%02x\t%s", attr, stamp) < 0)
            die("out of memory");
        if (plen > MAX_PATH_LEN) {
            problem("DEPTH", "directories nested too deeply");
        } else {
            if (nstack == cap_stack)
                stack = xrealloc(stack, (cap_stack = cap_stack ? cap_stack * 2 : 64) * sizeof *stack);
            stack[nstack++] = (struct pending){first, strdup(path)};
        }
        /* a leading D/F marks the kind; it is printed first */
        char *l2;
        if (asprintf(&l2, "D%s", line) < 0)
            die("out of memory");
        free(line);
        add_item(path, l2);
        return;
    }

    u64 n = 0, need = ((u64)size + v->bpc - 1) / v->bpc, frags = 0;
    int ok = 1;
    u32 *list = NULL;
    if (size || first)
        list = claim(v, first, path, &n, &ok);
    if (ok && n < need) {
        problem("SIZE", "%s: size %u needs %llu clusters, chain has %llu", path, size,
                (unsigned long long)need, (unsigned long long)n);
        ok = 0;
    } else if (n > need && !(size == 0 && n == 1)) {
        problem("LONG", "%s: size %u needs %llu clusters, chain has %llu", path, size,
                (unsigned long long)need, (unsigned long long)n);
    }
    char hash[32] = "-";
    if (ok) {
        struct hash h = {0xFFFFFFFFu, 1, 0};
        u64 left = size;
        for (u64 i = 0; i < n && left; i++) {
            u64 k = left < v->bpc ? left : v->bpc;
            hash_add(&h, cluster_ptr(v, list[i]), k);
            left -= k;
        }
        snprintf(hash, sizeof hash, "%08x-%08x", ~h.crc, h.b << 16 | h.a);
    }
    for (u64 i = 0; i < n; i++)
        frags += i == 0 || list[i] != list[i - 1] + 1;
    free(list);
    if (asprintf(&line, "F%02x\t%s\t%u\t%s\t%llu", attr, stamp, size, hash,
                 (unsigned long long)frags) < 0)
        die("out of memory");
    add_item(path, line);
}

static void check_dir(struct vol *v, u32 first, const char *path)
{
    const char *shown = *path ? path : "/";
    u64 n;
    int ok;
    u32 *list = claim(v, first, shown, &n, &ok);
    char **names = NULL;
    size_t nn = 0;
    for (u64 i = 0; i < n; i++) {
        const u8 *p = cluster_ptr(v, list[i]);
        for (u64 o = 0; o < v->bpc; o += 64) {
            if (p[o] == 0x00 || p[o] == 0xFF)
                goto end;
            if (p[o] != 0xE5)
                one_dirent(v, p + o, path, &names, &nn);
        }
    }
end:
    if (nn)
        qsort(names, nn, sizeof *names, cmp_name);
    for (size_t i = 1; i < nn; i++)
        if (!strcasecmp(names[i - 1], names[i]))
            problem("DUP", "%s: two entries called %s", shown, names[i]);
    for (size_t i = 0; i < nn; i++)
        free(names[i]);
    free(names);
    free(list);
}

static void check_volume(u64 off, u64 size, u32 want_bpc)
{
    struct vol v = {0};
    if (off > img_size || size > img_size - off) {
        problem("BOUNDS", "partition runs past the end of the image");
        return;
    }
    if (size < 0x2000) {
        problem("BOUNDS", "partition is too small");
        return;
    }
    const u8 *sb = v.base = img + off;
    if (memcmp(sb, "FATX", 4)) {
        problem("SUPER", "no FATX superblock");
        return;
    }
    u32 spc = le32(sb + 8);
    if (!spc || spc > 1024 || (spc & (spc - 1))) {
        problem("SUPER", "sectors per cluster is %u", spc);
        return;
    }
    if (le32(sb + 12) != 1)
        problem("SUPER", "root cluster is %u", le32(sb + 12));
    int nul = 0;
    for (int i = 0; i < 32; i++)
        nul |= le16(sb + 16 + i * 2) == 0;
    if (!nul)
        problem("SUPER", "volume name is not terminated");
    for (int i = 0x50; i < 0x1000; i++)
        if (sb[i] != 0xFF) {
            problem("SUPER", "superblock padding at 0x%x is not FF", i);
            break;
        }
    /* memory units start at byte 0 and count in 4096-byte sectors */
    v.bpc = spc * (!off && spc <= 4 ? 4096ULL : 512ULL);
    if (want_bpc && v.bpc != want_bpc)
        problem("SUPER", "cluster size is %llu, expected %u", (unsigned long long)v.bpc, want_bpc);

    v.entries = size / v.bpc + 1;
    v.wide = v.entries >= 0xFFF0;
    v.fat_bytes = (v.entries * (v.wide ? 4 : 2) + 4095) / 4096 * 4096;
    u64 data = 0x1000 + v.fat_bytes;
    if (data + v.bpc > size) {
        problem("BOUNDS", "no room for a single data cluster");
        return;
    }
    v.fat = sb + 0x1000;
    v.data = sb + data;
    v.clusters = (size - data) / v.bpc;
    v.used = calloc(v.clusters + 1, 1);
    if (!v.used)
        die("out of memory");

    if (fat_get(&v, 0) != 0xFFFFFFF8u)
        problem("FAT", "entry 0 is 0x%x", fat_get(&v, 0));
    u64 freec = 0, badc = 0, shown = 0;
    for (u64 c = 1; c <= v.clusters; c++) {
        u32 e = fat_get(&v, c);
        freec += e == 0;
        badc += e == E_BAD;
        if (e > v.clusters && e < E_BAD && shown++ < MAX_SHOWN)
            problem("FAT", "entry %llu has invalid value 0x%x", (unsigned long long)c, e);
    }
    for (u64 b = (v.clusters + 1) * (v.wide ? 4 : 2); b < v.fat_bytes; b++)
        if (v.fat[b]) {
            problem("FAT", "table is not zero past the last cluster (byte 0x%llx)",
                    (unsigned long long)b);
            break;
        }

    nitems = nstack = 0;
    check_dir(&v, 1, "");
    while (nstack) {
        struct pending p = stack[--nstack];
        check_dir(&v, p.first, p.path);
        free(p.path);
    }

    u64 leaked = 0;
    for (u64 c = 1; c <= v.clusters; c++) {
        u32 e = fat_get(&v, c);
        if (e && e != E_BAD && !v.used[c] && leaked++ < MAX_SHOWN)
            problem("LEAK", "cluster %llu is allocated but unreferenced", (unsigned long long)c);
    }
    if (leaked > MAX_SHOWN)
        problem("LEAK", "%llu unreferenced clusters in all", (unsigned long long)leaked);

    if (nitems)
        qsort(items, nitems, sizeof *items, cmp_item);
    printf("V\t%s\t%llu\t%d\t%llu\t%llu\t%llu\n", part, (unsigned long long)v.bpc,
           v.wide ? 32 : 16, (unsigned long long)v.clusters, (unsigned long long)freec,
           (unsigned long long)badc);
    for (size_t i = 0; i < nitems; i++) {
        printf("%c\t%s\t%s\t%s\n", items[i].line[0], part, items[i].path, items[i].line + 1);
        free(items[i].path);
        free(items[i].line);
    }
    free(v.used);
}

/* ---- whole disk ---- */
struct slot { const char *name; u64 off, size; };
static const struct slot fixed[] = { /* in partition table order */
    {"E", 0xABE80000ULL, 0x1312D6000ULL}, {"C", 0x8CA80000ULL, 0x1F400000ULL},
    {"X", 0x80000ULL, 0x2EE00000ULL},     {"Y", 0x2EE80000ULL, 0x2EE00000ULL},
    {"Z", 0x5DC80000ULL, 0x2EE00000ULL},
};

static int has_super(u64 off)
{
    return off + 0x1000 <= img_size && !memcmp(img + off, "FATX", 4);
}

static void check_disk(void)
{
    static const char *letters[14] = {"E", "C", "X", "Y", "Z", "F", "G", "P8", "P9",
                                      "P10", "P11", "P12", "P13", "P14"};
    u64 usable = img_size / 512 * 512;
    if (img_size < 0x80000) {
        problem("BOUNDS", "too small for a disk and no superblock at 0");
        return;
    }
    if (memcmp(img + 0x600, "BRFR", 4))
        printf("N\t-\tno refurb sector\n");
    if (memcmp(img, "****PARTINFO****", 16)) {
        for (int i = 0; i < 5; i++) {
            part = fixed[i].name;
            if (fixed[i].off >= usable) {
                printf("N\t%s\tpast the end of the image\n", part);
                continue;
            }
            check_volume(fixed[i].off, fixed[i].size, 16384);
        }
        if (usable > F_START) {
            part = "F";
            check_volume(F_START, (usable < LBA28_END ? usable : LBA28_END) - F_START, 0);
        }
        if (has_super(LBA28_END)) {
            part = "G";
            check_volume(LBA28_END, usable - LBA28_END, 0);
        }
        return;
    }
    for (int i = 16; i < 48; i++)
        if (img[i]) {
            problem("TABLE", "reserved bytes are not zero");
            break;
        }
    u64 start[14], end[14];
    int n = 0;
    for (int i = 0; i < 14; i++) {
        const u8 *e = img + 48 + i * 32;
        if (!(le32(e + 16) & 0x80000000u))
            continue;
        part = letters[i];
        u64 s = le32(e + 20) * 512ULL, len = le32(e + 24) * 512ULL;
        if (s < 0x80000)
            problem("TABLE", "partition starts inside the reserved area");
        if (i < 5 && (s != fixed[i].off || len != fixed[i].size))
            problem("TABLE", "partition is not at its standard place");
        for (int k = 0; k < n; k++)
            if (s < end[k] && start[k] < s + len)
                problem("TABLE", "partition overlaps another");
        start[n] = s;
        end[n++] = s + len;
        check_volume(s, len, i < 5 ? 16384 : 0);
    }
    part = "-";
    if (!n)
        problem("TABLE", "no partition is in use");
}

int main(int argc, char **argv)
{
    if (argc != 2 && argc != 4)
        die("usage: fatxcheck IMAGE [OFFSET SIZE]");
    int fd = open(argv[1], O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    struct stat st;
    if (fd < 0 || fstat(fd, &st))
        die("cannot open the image");
    if (!S_ISREG(st.st_mode))
        die("only regular image files are accepted");
    img_size = (u64)st.st_size;
    if (!img_size)
        die("the image is empty");
    img = mmap(NULL, img_size, PROT_READ, MAP_PRIVATE | MAP_NORESERVE, fd, 0);
    if (img == MAP_FAILED)
        die("cannot map the image");
    crc_init();
    if (argc == 4) {
        part = "FATX";
        check_volume(strtoull(argv[2], NULL, 0), strtoull(argv[3], NULL, 0), 0);
    } else if (has_super(0)) {
        part = "FATX";
        check_volume(0, img_size, 0);
    } else {
        check_disk();
    }
    free(items);
    free(stack);
    if (fflush(stdout) || ferror(stdout))
        die("write error");
    return problems ? 1 : 0;
}
