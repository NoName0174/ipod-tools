// Helper for the iPod Nano 5G music sync tool (uses libgpod).
// Commands:
//   ipod_music list   <mountpoint>
//   ipod_music add    <mountpoint> <manifest.tsv>
// Manifest columns (tab separated, one track per line):
//   src_path, title, artist, album, albumartist, genre, composer, comment,
//   track_nr, tracks, cd_nr, cds, year, duration_ms, bitrate_kbps,
//   samplerate, channels, filetype
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <time.h>
#include <zlib.h>
#include <glib.h>
#include <gpod/itdb.h>

#define MAX_LINE 65536

// libgpod 0.8.3 has a bug when parsing compressed iTunesCDB.
// Work around it: expand iTunesCDB to an uncompressed temporary iTunesDB,
// parse that, then let itdb_write() write the compressed DB again.
// Nano 5G needs the compressed iTunesCDB. libgpod decides this from
// Device/SysInfoExtended when that file exists; on some iPods it then
// falls back to plain iTunesDB. Hide SysInfoExtended for the run so libgpod
// picks the compressed format from the model number.
static int hide_sysinfo_ext(char *mp) {
    char a[4096], b[4096];
    snprintf(a, sizeof(a), "%s/iPod_Control/Device/SysInfoExtended", mp);
    snprintf(b, sizeof(b), "%s/iPod_Control/Device/SysInfoExtended.toolbak", mp);
    if (rename(a, b) == 0) return 1;
    return 0;
}

static void restore_sysinfo_ext(char *mp, int hidden) {
    if (!hidden) return;
    char a[4096], b[4096];
    snprintf(a, sizeof(a), "%s/iPod_Control/Device/SysInfoExtended", mp);
    snprintf(b, sizeof(b), "%s/iPod_Control/Device/SysInfoExtended.toolbak", mp);
    rename(b, a);
}

static int prepare_parse(char *mp) {
    char cdb[4096], db[4096], bak[4096];
    snprintf(cdb, sizeof(cdb), "%s/iPod_Control/iTunes/iTunesCDB", mp);
    snprintf(db,  sizeof(db),  "%s/iPod_Control/iTunes/iTunesDB",  mp);
    snprintf(bak, sizeof(bak), "%s/iPod_Control/iTunes/iTunesCDB.toolbak", mp);
    FILE *f = fopen(cdb, "rb");
    if (!f) return 0; // no CDB, plain parse
    fseek(f, 0, SEEK_END);
    long fsz = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (fsz < 12) { fclose(f); return 0; }
    unsigned char *buf = malloc(fsz);
    if (fread(buf, 1, fsz, f) != (size_t)fsz) { fclose(f); free(buf); return 0; }
    fclose(f);
    if (memcmp(buf, "mhbd", 4) != 0) { free(buf); return 0; }
    unsigned int hdr, total;
    memcpy(&hdr, buf + 4, 4);
    memcpy(&total, buf + 8, 4);
    unsigned char flag = buf[0xa8];
    if (flag != 1 || hdr >= (unsigned int)fsz) {
        // already uncompressed or unexpected: just use it as-is
        free(buf);
        return 0;
    }
    // decompress the body (everything after the header)
    uLongf outcap = (uLongf)total * 64 + 65536;
    unsigned char *out = NULL;
    int ok = 0;
    for (int tries = 0; tries < 8; tries++) {
        out = realloc(out, outcap);
        uLongf outlen = outcap;
        int r = uncompress(out, &outlen, buf + hdr, (uLong)fsz - hdr);
        if (r == Z_OK) {
            // build uncompressed mhbd
            unsigned char *whole = malloc(hdr + outlen);
            memcpy(whole, buf, hdr);
            whole[0xa8] = 0;
            unsigned int newtotal = hdr + (unsigned int)outlen;
            memcpy(whole + 8, &newtotal, 4);
            memcpy(whole + hdr, out, outlen);
            FILE *o = fopen(db, "wb");
            if (o) {
                fwrite(whole, 1, hdr + outlen, o);
                fclose(o);
                ok = 1;
            }
            free(whole);
            break;
        }
        outcap *= 2;
    }
    free(out);
    free(buf);
    if (!ok) return 0;
    rename(cdb, bak);
    return 1;
}

static void cleanup_parse(char *mp, int had_bak) {
    if (!had_bak) return;
    char cdb[4096], db[4096], bak[4096];
    snprintf(cdb, sizeof(cdb), "%s/iPod_Control/iTunes/iTunesCDB", mp);
    snprintf(db,  sizeof(db),  "%s/iPod_Control/iTunes/iTunesDB",  mp);
    snprintf(bak, sizeof(bak), "%s/iPod_Control/iTunes/iTunesCDB.toolbak", mp);
    if (access(cdb, F_OK) != 0) {
        // No new CDB was written (list or failed write): put the old one back.
        rename(bak, cdb);
        FILE *f = fopen(db, "wb");  // keep an empty iTunesDB, like iTunes does
        if (f) fclose(f);
    } else {
        // itdb_write made a new CDB: drop the old one.
        remove(bak);
    }
}

static char *field(char **p, int last) {
    if (!*p) return NULL;
    char *s = *p;
    if (last) {
        *p = NULL;
        return s;
    }
    char *t = strchr(s, '\t');
    if (!t) { *p = NULL; return s; }
    *t = 0;
    *p = t + 1;
    return s;
}

static char *dupstr(const char *s) {
    if (!s || !*s) return NULL;
    return g_strdup(s);
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "usage: %s list <mountpoint> | add <mountpoint> <manifest.tsv>\n", argv[0]);
        return 1;
    }
    char *mp = argv[2];
    GError *err = NULL;
    // SysInfoExtended must stay in place: the Nano 5G needs it for the SQLite
    // music database layout. Do not hide it.
    int hid_sie = 0;
    int had_bak = prepare_parse(mp);
    Itdb_iTunesDB *db = itdb_parse(mp, &err);
    if (!db) {
        fprintf(stderr, "parse failed: %s\n", err ? err->message : "?");
        cleanup_parse(mp, had_bak);
        restore_sysinfo_ext(mp, hid_sie);
        return 2;
    }
    const Itdb_IpodInfo *info = db->device ? itdb_device_get_ipod_info(db->device) : NULL;
    fprintf(stderr, "iPod: %s, tracks before: %u\n",
            info ? info->model_number : "?", g_list_length(db->tracks));

    if (strcmp(argv[1], "list") == 0) {
        int n = 0;
        for (GList *l = db->tracks; l; l = l->next) {
            Itdb_Track *t = l->data;
            printf("%3d. %s \t|\t %s \t|\t %s \t|\t %d ms \t|\t %s\n",
                   ++n, t->title ? t->title : "?", t->artist ? t->artist : "?",
                   t->album ? t->album : "?", t->tracklen, t->ipod_path ? t->ipod_path : "?");
        }
        printf("total: %d\n", n);
        fflush(stdout);
        cleanup_parse(mp, had_bak);
        restore_sysinfo_ext(mp, hid_sie);
        _exit(0);
    }

    if (strcmp(argv[1], "art") == 0 && argc >= 4) {
        const char *dir = argv[3];
        int set = 0, already = 0, missing = 0;
        const char *exts[] = { "img", "jpg", "jpeg", "png", NULL };
        for (GList *l = db->tracks; l; l = l->next) {
            Itdb_Track *t = l->data;
            if (itdb_track_has_thumbnails(t)) { already++; continue; }
            if (!t->ipod_path) { missing++; continue; }
            const char *base = strrchr(t->ipod_path, ':');
            base = base ? base + 1 : t->ipod_path;
            char stem[512];
            snprintf(stem, sizeof(stem), "%s", base);
            char *dot = strrchr(stem, '.');
            if (dot) *dot = 0;  // strip .mp3, covers are saved by stem name
            gboolean ok = FALSE;
            for (int i = 0; exts[i] && !ok; i++) {
                char path[4096];
                snprintf(path, sizeof(path), "%s/%s.%s", dir, stem, exts[i]);
                gchar *data = NULL;
                gsize len = 0;
                if (!g_file_get_contents(path, &data, &len, NULL)) continue;
                if (itdb_track_set_thumbnails_from_data(t, (guchar *)data, len)) {
                    set++;
                    ok = TRUE;
                }
                g_free(data);
            }
            if (!ok) missing++;
        }
        fprintf(stderr, "art: set=%d already=%d missing=%d\n", set, already, missing);
        if (!itdb_write(db, &err)) {
            fprintf(stderr, "write failed: %s\n", err ? err->message : "?");
            cleanup_parse(mp, had_bak);
            restore_sysinfo_ext(mp, hid_sie);
            return 3;
        }
        fprintf(stderr, "write ok\n");
        cleanup_parse(mp, had_bak);
        restore_sysinfo_ext(mp, hid_sie);
        _exit(0);
    }

    if (strcmp(argv[1], "add") != 0 || argc < 4) {
        fprintf(stderr, "bad command\n");
        cleanup_parse(mp, had_bak);
        return 1;
    }

    FILE *mf = fopen(argv[3], "r");
    if (!mf) { perror("manifest"); cleanup_parse(mp, had_bak); return 1; }
    Itdb_Playlist *mpl = itdb_playlist_mpl(db);
    if (!mpl) { fprintf(stderr, "no master playlist\n"); return 2; }

    char line[MAX_LINE];
    int added = 0, failed = 0;
    time_t now = time(NULL);
    while (fgets(line, sizeof(line), mf)) {
        size_t ln = strlen(line);
        while (ln && (line[ln-1] == '\n' || line[ln-1] == '\r')) line[--ln] = 0;
        if (!ln) continue;
        char *p = line;
        char *src       = field(&p, 0);
        char *title     = field(&p, 0);
        char *artist    = field(&p, 0);
        char *album     = field(&p, 0);
        char *albumart  = field(&p, 0);
        char *genre     = field(&p, 0);
        char *composer  = field(&p, 0);
        char *comment   = field(&p, 0);
        char *tracknr   = field(&p, 0);
        char *tracks    = field(&p, 0);
        char *cdnr      = field(&p, 0);
        char *cds       = field(&p, 0);
        char *year      = field(&p, 0);
        char *dur       = field(&p, 0);
        char *bitrate   = field(&p, 0);
        char *srate     = field(&p, 0);
        char *chans     = field(&p, 0);
        char *filetype  = field(&p, 1);
        if (!src) continue;

        Itdb_Track *t = itdb_track_new();
        t->title = dupstr(title);
        t->artist = dupstr(artist);
        t->album = dupstr(album);
        t->albumartist = dupstr(albumart);
        t->genre = dupstr(genre);
        t->composer = dupstr(composer);
        t->comment = dupstr(comment);
        t->filetype = dupstr(filetype);
        t->track_nr = tracknr ? atoi(tracknr) : 0;
        t->tracks = tracks ? atoi(tracks) : 0;
        t->cd_nr = cdnr ? atoi(cdnr) : 1;
        t->cds = cds ? atoi(cds) : 1;
        t->year = year ? atoi(year) : 0;
        t->tracklen = dur ? atoi(dur) : 0;
        t->bitrate = bitrate ? atoi(bitrate) : 0;
        t->samplerate = srate ? (guint16)atoi(srate) : 44100;
        t->samplerate_low = 0;
        t->time_added = now;
        t->time_modified = now;
        t->time_played = 0;
        t->mediatype = ITDB_MEDIATYPE_AUDIO;
        t->visible = 1;
        t->checked = 1;
        t->rating = 0;
        t->volume = 0;
        if (chans && atoi(chans) > 0) { /* channels not stored directly in track */ }

        itdb_track_add(db, t, -1);
        itdb_playlist_add_track(mpl, t, -1);

        GError *cerr = NULL;
        if (!itdb_cp_track_to_ipod(t, src, &cerr)) {
            fprintf(stderr, "copy failed for %s: %s\n", src, cerr ? cerr->message : "?");
            if (cerr) g_error_free(cerr);
            itdb_playlist_remove_track(mpl, t);
            itdb_track_remove(t);
            failed++;
            continue;
        }
        added++;
        fprintf(stderr, "  + %s\n", title ? title : src);
    }
    fclose(mf);

    fprintf(stderr, "added %d, failed %d, writing database...\n", added, failed);
    if (!itdb_write(db, &err)) {
        fprintf(stderr, "write failed: %s\n", err ? err->message : "?");
        cleanup_parse(mp, had_bak);
        restore_sysinfo_ext(mp, hid_sie);
        return 3;
    }
    fprintf(stderr, "write ok\n");
    fprintf(stderr, "REMOVE_BACKUP=%d hid_sysinfo_ext=%d\n", had_bak, hid_sie);
    cleanup_parse(mp, had_bak);
    restore_sysinfo_ext(mp, hid_sie);
    // libgpod double-frees on exit in some builds; skip normal cleanup
    _exit(failed ? 4 : 0);
}
