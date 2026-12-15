/* SPDX-License-Identifier: GPL-3.0-or-later
 * Local absolute-lease extension linked with the pinned USTC POFSwitch.
 * Its MM lookup, priority competition, instructions and forwarding remain upstream.
 */
#include "pof_datapath.h"
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define LEASE_MAGIC UINT32_C(0x53544d01)
#define LOOKUP_STAGE 0x52
#define FLUSH_FLAG 7

extern uint32_t __real_poflr_add_flow_entry(pof_flow_entry *, struct pof_local_resource *);
extern uint32_t __real_poflr_modify_flow_entry(pof_flow_entry *, struct pof_local_resource *);
extern uint32_t __real_poflr_delete_flow_entry(pof_flow_entry *, struct pof_local_resource *);
extern struct entryInfo *__real_poflr_entry_lookup(const uint8_t *, const uint8_t *,
                                                   const struct tableInfo *);
extern uint32_t __real_pofdp_instruction_execute(POFDP_ARG);
extern uint32_t __real_pof_parse_msg_from_controller(char *, struct pof_datapath *);

/* A rejected/expired allocation retains its controller index, but has no live
 * MM entry. A later MODIFY can install into that slot, and DELETE releases it. */
struct lease_slot {
    struct pof_local_resource *lr;
    pof_flow_entry rule;
    struct entryInfo *live;
    struct lease_slot *next;
};
static struct lease_slot *slots;
static struct pofdp_packet *active_packet;
static pthread_mutex_t transactions;
static FILE *journal;
static const char *journal_path;
static void flush_for(uint32_t trial);
static uint32_t read32(const uint8_t *p);

static void fail(const char *reason)
{
    perror(reason);
    abort();
}

__attribute__((constructor)) static void lease_start(void)
{
    pthread_mutexattr_t attr;
    pthread_mutexattr_init(&attr);
    pthread_mutexattr_settype(&attr, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&transactions, &attr);
    pthread_mutexattr_destroy(&attr);
    journal_path = getenv("STATIM_LEASE_LOG");
    if (journal_path) {
        journal = fopen(journal_path, "w");
        if (!journal) fail("Statim lease journal");
        setvbuf(journal, NULL, _IOFBF, 65536);
        fputs("time_ns\tevent\tseq\tgeneration\tdeadline_ns\tflag\n", journal);
        fflush(journal);
    }
}

static uint64_t lease_now(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) fail("CLOCK_MONOTONIC");
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + ts.tv_nsec;
}

static int marked(const pof_flow_entry *f)
{
    return f->table_type == POF_MM_TABLE && (f->cookie_mask >> 32) == LEASE_MAGIC;
}

static void record(uint64_t now, const char *event, const pof_flow_entry *f,
                   uint32_t seq, unsigned flag)
{
    if (journal && fprintf(journal, "%" PRIu64 "\t%s\t%" PRIu32 "\t%" PRIu32 "\t%" PRIu64 "\t%u\n",
                           now, event, seq, (uint32_t)f->cookie_mask, (uint64_t)f->cookie, flag) < 0)
        fail("Statim lease journal");
    if (journal && strcmp(event,"lookup") && fflush(journal)) fail("Statim journal flush");
}

/* Both controller operations and the entire packet instruction sequence hold
 * this lock. An MM result can therefore be used through dispatch without a
 * concurrent MODIFY freeing its instructions. PacketOut may re-enter locally. */
uint32_t __wrap_pof_parse_msg_from_controller(char *message, struct pof_datapath *dp)
{
    pthread_mutex_lock(&transactions);
    uint32_t result = __real_pof_parse_msg_from_controller(message, dp);
    pthread_mutex_unlock(&transactions);
    return result;
}

uint32_t __wrap_pofdp_instruction_execute(POFDP_ARG)
{
    pthread_mutex_lock(&transactions);
    struct pofdp_packet *previous = active_packet;
    active_packet = dpp;
    const uint8_t *packet = dpp->buf_offset;
    uint32_t result;
    if (journal && dpp->left_len>=39 && packet[12]==0x88 && packet[13]==0xb5 &&
        packet[14]==LOOKUP_STAGE && packet[15]==7 && packet[18]==FLUSH_FLAG) {
        flush_for(read32(packet+19));
        dpp->packet_done = TRUE;
        result = POF_OK;
    } else {
        result = __real_pofdp_instruction_execute(dpp, lr);
    }
    active_packet = previous;
    pthread_mutex_unlock(&transactions);
    return result;
}

static struct lease_slot **slot_for(const pof_flow_entry *f, struct pof_local_resource *lr)
{
    struct lease_slot **pos;
    for (pos = &slots; *pos; pos = &(*pos)->next)
        if ((*pos)->lr == lr && (*pos)->rule.index == f->index &&
            (*pos)->rule.table_id == f->table_id && (*pos)->rule.table_type == f->table_type)
            break;
    return pos;
}

static struct entryInfo *find_entry(const pof_flow_entry *f, struct pof_local_resource *lr)
{
    uint8_t id;
    if (poflr_table_id_to_ID(f->table_type, f->table_id, &id, lr) != POF_OK) return NULL;
    struct tableInfo *table = poflr_get_table_with_ID(id, lr);
    return table ? poflr_entry_get_with_index(f->index, table) : NULL;
}

static void withdraw(struct lease_slot *slot)
{
    if (__real_poflr_delete_flow_entry(&slot->rule, slot->lr) != POF_OK)
        fail("Statim lease withdrawal");
    slot->live = NULL;
}

static uint32_t leased_write(pof_flow_entry *f, struct pof_local_resource *lr)
{
    struct lease_slot **pos = slot_for(f, lr);
    if (!*pos) {
        *pos = calloc(1, sizeof **pos);
        if (!*pos) fail("Statim lease allocation");
        (*pos)->lr = lr;
        (*pos)->rule = *f;
    }
    struct lease_slot *slot = *pos;
    uint64_t t = lease_now();
    if (t >= f->cookie) {
        record(t, "reject", f, 0, 0);
        return POF_OK;
    }
    const int had_old = slot->live != NULL;
    uint32_t rc = had_old ? __real_poflr_modify_flow_entry(f,lr) : __real_poflr_add_flow_entry(f,lr);
    if (rc != POF_OK) {
        slot->live = find_entry(f,lr);
        return rc;
    }

    /* Commit while lookups are excluded. A write crossing expiry is rolled
     * back before its rule is visible. Retain a still-valid predecessor. */
    t = lease_now();
    if (t >= f->cookie) {
        if (had_old && t < slot->rule.cookie) {
            if (__real_poflr_modify_flow_entry(&slot->rule,lr) != POF_OK)
                fail("Statim lease rollback");
            slot->live = find_entry(&slot->rule,lr);
            if (!slot->live) fail("Statim restored entry missing");
        } else {
            slot->rule = *f;
            withdraw(slot);
        }
        record(t, "reject", f, 0, 0);
        return POF_OK;
    }
    slot->rule = *f;
    slot->live = find_entry(f,lr);
    if (!slot->live) fail("Statim installed entry missing");
    record(t, "install", f, 0, 0);
    return POF_OK;
}

uint32_t __wrap_poflr_add_flow_entry(pof_flow_entry *f, struct pof_local_resource *lr)
{
    return marked(f) ? leased_write(f,lr) : __real_poflr_add_flow_entry(f,lr);
}
uint32_t __wrap_poflr_modify_flow_entry(pof_flow_entry *f, struct pof_local_resource *lr)
{
    return marked(f) ? leased_write(f,lr) : __real_poflr_modify_flow_entry(f,lr);
}
uint32_t __wrap_poflr_delete_flow_entry(pof_flow_entry *f, struct pof_local_resource *lr)
{
    struct lease_slot **pos = slot_for(f,lr), *slot = *pos;
    if (!slot) return __real_poflr_delete_flow_entry(f,lr);
    if (slot->live) withdraw(slot);
    *pos = slot->next;
    free(slot);
    return POF_OK;
}

static uint32_t read32(const uint8_t *p)
{
    return (uint32_t)p[0]<<24 | (uint32_t)p[1]<<16 | (uint32_t)p[2]<<8 | p[3];
}

static void flush_for(uint32_t trial)
{
    if (!journal) return;
    if (fflush(journal)) fail("Statim journal flush");
    size_t n = strlen(journal_path)+16;
    char marker[n];
    snprintf(marker,n,"%s.flush",journal_path);
    FILE *ack = fopen(marker,"w");
    if (!ack || fprintf(ack,"%" PRIu32 "\n",trial)<0 || fclose(ack)) fail("Statim flush receipt");
}

struct entryInfo *__wrap_poflr_entry_lookup(const uint8_t *packet,const uint8_t *metadata,
                                            const struct tableInfo *table)
{
    const int lookup = active_packet && packet == active_packet->buf_offset &&
        active_packet->left_len >= 39 && packet[12]==0x88 && packet[13]==0xb5 &&
        packet[14]==LOOKUP_STAGE && packet[15]==7;
    for (;;) {
        struct entryInfo *found = __real_poflr_entry_lookup(packet,metadata,table);
        if (!found) return NULL;
        struct lease_slot *slot;
        for (slot=slots; slot && slot->live!=found; slot=slot->next) {}
        if (!slot) return found;
        const uint64_t t = lease_now();
        const uint32_t seq = lookup ? read32(packet+23) : 0;
        const unsigned flag = lookup ? packet[18] : 0;
        if (t < slot->rule.cookie) {
            record(t,"lookup",&slot->rule,seq,flag);
            return found;
        }
        record(t,"expired",&slot->rule,seq,flag);
        withdraw(slot);
        /* Retry upstream mask/priority selection without the expired candidate. */
    }
}
