/*
 * kcapture: record vcharge's kconvert and kstep calls, for replay on the
 * host (rust/vcharge-core/src/replay.rs, tests/test_vcharge_replay.py).
 *
 * For every call it writes one line to out=FILE:
 *
 *   C <raw> <cfg> <meas>                          kconvert: in, in, result
 *   K <kernel> <cfg> <meas> <r18> <r16> <duty> <kernel after>   kstep
 *
 * Structs are hex dumps of guest RAM.  Each dump is longer than the
 * struct; the replay decodes the prefix it needs.
 *
 * The calls are found by address (arguments, all hex):
 *   conv=   kconvert's entry        conv_ret=  the insn after its call
 *   step=   kstep's entry           step_ret=  the insn after its call
 *
 * AVR calling convention at the entries (LLVM, as in the image):
 *   kconvert(sret r24:r25, &Raw r22:r23, &ValidConfig r20:r21)
 *   kstep(&mut Kernel r24:r25, &ValidConfig r22:r23, &Meas r20:r21,
 *         cmd.stop r18, cmd.start r16) -> duty r24:r25
 *
 * Build: gcc -shared -fPIC -O2 $(pkg-config --cflags glib-2.0) \
 *            -I third_party/qemu/include/plugins kcapture.c -o kcapture.so
 */

#include <glib.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <qemu-plugin.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

#define OFFSET_DATA 0x800000u   /* AVR data space in QEMU's address map */
#define N_KERNEL 80
#define N_CFG    64
#define N_MEAS   16
#define N_RAW    16

enum { AT_CONV, AT_CONV_RET, AT_STEP, AT_STEP_RET, AT_N };

static uint64_t addr[AT_N];
static FILE *out;
static struct qemu_plugin_register *reg[32];
static GString *line;
static uint16_t conv_sret, step_kernel;
static GByteArray *buf;

static uint8_t rd8(int r)
{
    g_byte_array_set_size(buf, 0);
    if (!reg[r] || !qemu_plugin_read_register(reg[r], buf) || buf->len < 1) {
        fprintf(stderr, "kcapture: cannot read r%d\n", r);
        exit(1);
    }
    return buf->data[0];
}

static uint16_t rd16(int r)
{
    return rd8(r) | (uint16_t)rd8(r + 1) << 8;
}

static void dump(uint16_t ptr, int n)
{
    g_byte_array_set_size(buf, 0);
    g_string_append_c(line, ' ');
    if (!qemu_plugin_read_memory_vaddr(OFFSET_DATA + ptr, buf, n)) {
        fprintf(stderr, "kcapture: cannot read RAM at 0x%04x\n", ptr);
        exit(1);
    }
    for (guint i = 0; i < buf->len; i++) {
        g_string_append_printf(line, "%02x", buf->data[i]);
    }
}

static void finish(void)
{
    g_string_append_c(line, '\n');
    fputs(line->str, out);
    g_string_truncate(line, 0);
}

static void on_insn(unsigned int vcpu, void *udata)
{
    switch ((uintptr_t)udata) {
    case AT_CONV:
        conv_sret = rd16(24);
        g_string_assign(line, "C");
        dump(rd16(22), N_RAW);
        dump(rd16(20), N_CFG);
        break;
    case AT_CONV_RET:
        if (line->len && line->str[0] == 'C') {
            dump(conv_sret, N_MEAS);
            finish();
        }
        break;
    case AT_STEP:
        step_kernel = rd16(24);
        g_string_assign(line, "K");
        dump(step_kernel, N_KERNEL);
        dump(rd16(22), N_CFG);
        dump(rd16(20), N_MEAS);
        g_string_append_printf(line, " %02x %02x", rd8(18), rd8(16));
        break;
    case AT_STEP_RET:
        if (line->len && line->str[0] == 'K') {
            g_string_append_printf(line, " %04x", rd16(24));
            dump(step_kernel, N_KERNEL);
            finish();
        }
        break;
    }
}

static void on_tb(struct qemu_plugin_tb *tb, void *udata)
{
    size_t n = qemu_plugin_tb_n_insns(tb);
    for (size_t i = 0; i < n; i++) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
        uint64_t va = qemu_plugin_insn_vaddr(insn);
        for (uintptr_t k = 0; k < AT_N; k++) {
            if (va == addr[k]) {
                qemu_plugin_register_vcpu_insn_exec_cb(insn, on_insn, QEMU_PLUGIN_CB_R_REGS,
                                                       (void *)k);
            }
        }
    }
}

static void on_vcpu_init(unsigned int vcpu, void *udata)
{
    g_autoptr(GArray) regs = qemu_plugin_get_registers();
    for (guint i = 0; i < regs->len; i++) {
        qemu_plugin_reg_descriptor *d = &g_array_index(regs, qemu_plugin_reg_descriptor, i);
        int r;
        char tail;
        if (sscanf(d->name, "r%d%c", &r, &tail) == 1 && r >= 0 && r < 32) {
            reg[r] = d->handle;
        }
    }
}

static void at_exit(void *udata)
{
    if (out) {
        fclose(out);
        out = NULL;
    }
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                                           int argc, char **argv)
{
    static const char *names[AT_N] = { "conv", "conv_ret", "step", "step_ret" };
    const char *path = NULL;
    int seen = 0;

    for (int i = 0; i < argc; i++) {
        char *eq = strchr(argv[i], '=');
        if (!eq) {
            continue;
        }
        *eq = 0;
        if (!strcmp(argv[i], "out")) {
            path = eq + 1;
        }
        for (int k = 0; k < AT_N; k++) {
            if (!strcmp(argv[i], names[k])) {
                addr[k] = strtoull(eq + 1, NULL, 16);
                seen |= 1 << k;
            }
        }
    }
    if (!path || seen != (1 << AT_N) - 1) {
        fprintf(stderr, "kcapture: needs out=, conv=, conv_ret=, step=, step_ret=\n");
        return -1;
    }
    out = fopen(path, "w");
    if (!out) {
        perror(path);
        return -1;
    }
    /* A line per call, flushed: a capture is complete even if QEMU is killed */
    setvbuf(out, NULL, _IOLBF, 0);
    line = g_string_new(NULL);
    buf = g_byte_array_new();
    qemu_plugin_register_vcpu_init_cb(id, on_vcpu_init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, on_tb, NULL);
    qemu_plugin_register_atexit_cb(id, at_exit, NULL);
    return 0;
}
