/*
 * LRC Viewer: a read-only DeaDBeeF GTK3 widget that shows the .lrc file next to
 * the playing track (01. Song.flac -> 01. Song.lrc). Timed lyrics follow playback,
 * with the current line brightened and centered; untimed files show as plain text.
 * It never writes anything and never goes online.
 */

#include <ctype.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#include <gtk/gtk.h>

/* streamer_get_playing_track_safe needs plugin API 1.16 (DeaDBeeF 1.9); pinning the level makes newer calls a compile error. */
#define DDB_API_LEVEL 16
#include <deadbeef/deadbeef.h>
#include <deadbeef/gtkui_api.h>

#define WIDGET_TYPE "lrcviewer"
#define TICK_MILLISECONDS 100
#define RECHECK_TICKS 20

static DB_functions_t *deadbeef;
static ddb_gtkui_t *gtkui_plugin;

typedef struct {
    double seconds;
    char *text;
} lyric_line_t;

typedef struct {
    ddb_gtkui_widget_t base;
    GtkWidget *text_view;
    GtkTextBuffer *buffer;
    GtkTextTag *dim_tag;
    GtkTextTag *current_tag;
    GtkTextMark *current_mark;
    guint timer_id;
    char *track_uri;
    char *lyrics_path;
    time_t lyrics_mtime;
    gboolean is_synced;
    gboolean has_lyrics;
    lyric_line_t *lines;
    int line_count;
    int current_index;
    int ticks_since_check;
} lrc_widget_t;

/* ---------- parsing ---------- */

static void free_lines (lrc_widget_t *widget) {
    for (int index = 0; index < widget->line_count; index++) {
        free (widget->lines[index].text);
    }
    free (widget->lines);
    widget->lines = NULL;
    widget->line_count = 0;
}

static int compare_lines (const void *first, const void *second) {
    const lyric_line_t *first_line = first;
    const lyric_line_t *second_line = second;
    if (first_line->seconds < second_line->seconds) {
        return -1;
    }
    if (first_line->seconds > second_line->seconds) {
        return 1;
    }
    return 0;
}

/* Parses "[mm:ss]", "[mm:ss.x]", "[mm:ss.xx]" or "[mm:ss.xxx]" at text; returns its length or 0. */
static int parse_timestamp (const char *text, double *seconds) {
    if (text[0] != '[' || !isdigit ((unsigned char)text[1])) {
        return 0;
    }
    const char *cursor = text + 1;
    long minutes = 0;
    while (isdigit ((unsigned char)*cursor)) {
        minutes = minutes * 10 + (*cursor++ - '0');
    }
    if (*cursor++ != ':' || !isdigit ((unsigned char)*cursor)) {
        return 0;
    }
    long whole_seconds = 0;
    while (isdigit ((unsigned char)*cursor)) {
        whole_seconds = whole_seconds * 10 + (*cursor++ - '0');
    }
    double fraction = 0;
    if (*cursor == '.' || *cursor == ':') {
        cursor++;
        double scale = 0.1;
        while (isdigit ((unsigned char)*cursor)) {
            fraction += (*cursor++ - '0') * scale;
            scale /= 10;
        }
    }
    if (*cursor != ']') {
        return 0;
    }
    *seconds = minutes * 60 + whole_seconds + fraction;
    return (int)(cursor - text) + 1;
}

/* Removes enhanced-LRC word timestamps such as <00:12.34> from a line, in place. */
static void strip_word_timestamps (char *text) {
    char *read_cursor = text;
    char *write_cursor = text;
    while (*read_cursor) {
        if (*read_cursor == '<' && isdigit ((unsigned char)read_cursor[1])) {
            char *closing = strchr (read_cursor, '>');
            if (closing) {
                read_cursor = closing + 1;
                continue;
            }
        }
        *write_cursor++ = *read_cursor++;
    }
    *write_cursor = '\0';
}

static char *trimmed_copy (const char *text) {
    while (*text == ' ' || *text == '\t') {
        text++;
    }
    size_t length = strlen (text);
    while (length > 0 && (text[length - 1] == ' ' || text[length - 1] == '\t')) {
        length--;
    }
    return strndup (text, length);
}

static char *read_lyrics_file (const char *path) {
    char *contents = NULL;
    gsize length = 0;
    if (!g_file_get_contents (path, &contents, &length, NULL)) {
        return NULL;
    }
    if (!g_utf8_validate (contents, length, NULL)) {
        char *converted = g_convert (contents, length, "UTF-8", "WINDOWS-1252", NULL, NULL, NULL);
        g_free (contents);
        contents = converted;
    }
    if (contents && strncmp (contents, "\xEF\xBB\xBF", 3) == 0) {
        memmove (contents, contents + 3, strlen (contents + 3) + 1);
    }
    return contents;
}

/* Fills widget->lines from the file contents; sets is_synced when any line is timed. */
static void parse_lyrics (lrc_widget_t *widget, char *contents) {
    int capacity = 64;
    widget->lines = malloc (sizeof (lyric_line_t) * capacity);
    widget->line_count = 0;
    double offset_seconds = 0;
    GPtrArray *untimed_lines = g_ptr_array_new_with_free_func (free);
    char *next_line = contents;
    while (next_line) {
        char *raw_line = next_line;
        char *newline = strchr (raw_line, '\n');
        if (newline) {
            *newline = '\0';
            next_line = newline + 1;
        }
        else {
            next_line = NULL;
        }
        size_t raw_length = strlen (raw_line);
        if (raw_length > 0 && raw_line[raw_length - 1] == '\r') {
            raw_line[raw_length - 1] = '\0';
        }
        double stamps[32];
        int stamp_count = 0;
        char *cursor = raw_line;
        while (*cursor == ' ') {
            cursor++;
        }
        int consumed;
        double seconds;
        while (stamp_count < 32 && (consumed = parse_timestamp (cursor, &seconds)) > 0) {
            stamps[stamp_count++] = seconds;
            cursor += consumed;
        }
        if (stamp_count == 0) {
            int offset_milliseconds;
            if (sscanf (cursor, "[offset:%d]", &offset_milliseconds) == 1) {
                offset_seconds = offset_milliseconds / 1000.0;
                continue;
            }
            /* Skip ID tags like [ar:...] and [ti:...]; keep everything else as plain text. */
            if (cursor[0] == '[' && strchr (cursor, ':') && cursor[strlen (cursor) - 1] == ']'
                && isalpha ((unsigned char)cursor[1])) {
                continue;
            }
            g_ptr_array_add (untimed_lines, trimmed_copy (raw_line));
            continue;
        }
        strip_word_timestamps (cursor);
        for (int stamp_index = 0; stamp_index < stamp_count; stamp_index++) {
            if (widget->line_count == capacity) {
                capacity *= 2;
                widget->lines = realloc (widget->lines, sizeof (lyric_line_t) * capacity);
            }
            double line_seconds = stamps[stamp_index] - offset_seconds;
            widget->lines[widget->line_count].seconds = line_seconds < 0 ? 0 : line_seconds;
            widget->lines[widget->line_count].text = trimmed_copy (cursor);
            widget->line_count++;
        }
    }

    widget->is_synced = widget->line_count > 0;
    if (widget->is_synced) {
        qsort (widget->lines, widget->line_count, sizeof (lyric_line_t), compare_lines);
    }
    else {
        for (guint index = 0; index < untimed_lines->len; index++) {
            if (widget->line_count == capacity) {
                capacity *= 2;
                widget->lines = realloc (widget->lines, sizeof (lyric_line_t) * capacity);
            }
            widget->lines[widget->line_count].seconds = 0;
            widget->lines[widget->line_count].text = strdup (g_ptr_array_index (untimed_lines, index));
            widget->line_count++;
        }
        /* Drop leading and trailing blank lines from plain lyrics. */
        while (widget->line_count > 0 && widget->lines[widget->line_count - 1].text[0] == '\0') {
            free (widget->lines[--widget->line_count].text);
        }
        int leading_blank_count = 0;
        while (leading_blank_count < widget->line_count && widget->lines[leading_blank_count].text[0] == '\0') {
            free (widget->lines[leading_blank_count++].text);
        }
        widget->line_count -= leading_blank_count;
        memmove (widget->lines, widget->lines + leading_blank_count, sizeof (lyric_line_t) * widget->line_count);
    }
    g_ptr_array_free (untimed_lines, TRUE);
}

/* ---------- display ---------- */

static void show_message (lrc_widget_t *widget, const char *message) {
    gtk_text_buffer_set_text (widget->buffer, "", -1);
    GtkTextIter end;
    gtk_text_buffer_get_end_iter (widget->buffer, &end);
    gtk_text_buffer_insert_with_tags (widget->buffer, &end, message, -1, widget->dim_tag, NULL);
}

static void render_lines (lrc_widget_t *widget) {
    gtk_text_buffer_set_text (widget->buffer, "", -1);
    GtkTextIter end;
    for (int index = 0; index < widget->line_count; index++) {
        const char *text = widget->lines[index].text;
        if (widget->is_synced && text[0] == '\0') {
            text = "\xE2\x99\xAA"; /* music note for instrumental gaps */
        }
        gtk_text_buffer_get_end_iter (widget->buffer, &end);
        gtk_text_buffer_insert (widget->buffer, &end, text, -1);
        if (index < widget->line_count - 1) {
            gtk_text_buffer_insert (widget->buffer, &end, "\n", -1);
        }
    }
    if (widget->is_synced) {
        GtkTextIter start;
        gtk_text_buffer_get_bounds (widget->buffer, &start, &end);
        gtk_text_buffer_apply_tag (widget->buffer, widget->dim_tag, &start, &end);
    }
    GtkTextIter start;
    gtk_text_buffer_get_start_iter (widget->buffer, &start);
    gtk_text_buffer_move_mark (widget->buffer, widget->current_mark, &start);
    gtk_text_view_scroll_to_mark (GTK_TEXT_VIEW (widget->text_view), widget->current_mark, 0, TRUE, 0, 0);
}

static void set_line_highlight (lrc_widget_t *widget, int index, gboolean highlighted) {
    if (index < 0 || index >= widget->line_count) {
        return;
    }
    GtkTextIter line_start;
    GtkTextIter line_end;
    gtk_text_buffer_get_iter_at_line (widget->buffer, &line_start, index);
    line_end = line_start;
    if (!gtk_text_iter_ends_line (&line_end)) {
        gtk_text_iter_forward_to_line_end (&line_end);
    }
    if (highlighted) {
        gtk_text_buffer_remove_tag (widget->buffer, widget->dim_tag, &line_start, &line_end);
        gtk_text_buffer_apply_tag (widget->buffer, widget->current_tag, &line_start, &line_end);
    }
    else {
        gtk_text_buffer_remove_tag (widget->buffer, widget->current_tag, &line_start, &line_end);
        gtk_text_buffer_apply_tag (widget->buffer, widget->dim_tag, &line_start, &line_end);
    }
}

static void update_highlight (lrc_widget_t *widget, double position_seconds) {
    if (!widget->is_synced || widget->line_count == 0) {
        return;
    }
    int new_index = -1;
    for (int index = 0; index < widget->line_count && widget->lines[index].seconds <= position_seconds; index++) {
        new_index = index;
    }
    if (new_index == widget->current_index) {
        return;
    }
    set_line_highlight (widget, widget->current_index, FALSE);
    set_line_highlight (widget, new_index, TRUE);
    widget->current_index = new_index;

    GtkTextIter line_start;
    gtk_text_buffer_get_iter_at_line (widget->buffer, &line_start, new_index < 0 ? 0 : new_index);
    gtk_text_buffer_move_mark (widget->buffer, widget->current_mark, &line_start);
    gtk_text_view_scroll_to_mark (GTK_TEXT_VIEW (widget->text_view), widget->current_mark, 0, TRUE, 0, 0.5);
}

/* ---------- track tracking ---------- */

static char *lyrics_path_for (const char *uri) {
    if (!uri || uri[0] != '/') {
        return NULL; /* only local files */
    }
    const char *last_slash = strrchr (uri, '/');
    const char *last_dot = strrchr (uri, '.');
    size_t stem_length = (last_dot && last_dot > last_slash) ? (size_t)(last_dot - uri) : strlen (uri);
    char *path = malloc (stem_length + 5);
    memcpy (path, uri, stem_length);
    strcpy (path + stem_length, ".lrc");
    return path;
}

static time_t modification_time (const char *path) {
    struct stat file_status;
    return (path && stat (path, &file_status) == 0) ? file_status.st_mtime : 0;
}

static void load_lyrics (lrc_widget_t *widget) {
    free_lines (widget);
    widget->has_lyrics = FALSE;
    widget->is_synced = FALSE;
    widget->current_index = -1;
    widget->lyrics_mtime = modification_time (widget->lyrics_path);
    char *contents = widget->lyrics_path ? read_lyrics_file (widget->lyrics_path) : NULL;
    if (contents) {
        parse_lyrics (widget, contents);
        g_free (contents);
    }
    if (widget->line_count > 0) {
        widget->has_lyrics = TRUE;
        render_lines (widget);
    }
    else {
        show_message (widget, "No lyrics");
    }
}

static gboolean on_tick (gpointer user_data) {
    lrc_widget_t *widget = user_data;
    DB_playItem_t *track = deadbeef->streamer_get_playing_track_safe ();
    if (!track) {
        if (widget->track_uri) {
            free (widget->track_uri);
            widget->track_uri = NULL;
            free (widget->lyrics_path);
            widget->lyrics_path = NULL;
            free_lines (widget);
            show_message (widget, "");
        }
        return G_SOURCE_CONTINUE;
    }

    deadbeef->pl_lock ();
    const char *uri = deadbeef->pl_find_meta (track, ":URI");
    gboolean track_changed = !widget->track_uri || !uri || strcmp (uri, widget->track_uri) != 0;
    if (track_changed) {
        free (widget->track_uri);
        widget->track_uri = uri ? strdup (uri) : NULL;
    }
    deadbeef->pl_unlock ();

    if (track_changed) {
        free (widget->lyrics_path);
        widget->lyrics_path = lyrics_path_for (widget->track_uri);
        widget->ticks_since_check = 0;
        load_lyrics (widget);
    }
    else if (++widget->ticks_since_check >= RECHECK_TICKS) {
        /* Pick up a .lrc that was added or changed while the track plays. */
        widget->ticks_since_check = 0;
        if (modification_time (widget->lyrics_path) != widget->lyrics_mtime) {
            load_lyrics (widget);
        }
    }

    if (widget->has_lyrics) {
        update_highlight (widget, deadbeef->streamer_get_playpos ());
    }
    deadbeef->pl_item_unref (track);
    return G_SOURCE_CONTINUE;
}

/* ---------- widget ---------- */

static void on_style_updated (GtkWidget *text_view, gpointer user_data) {
    lrc_widget_t *widget = user_data;
    GdkRGBA foreground;
    gtk_style_context_get_color (gtk_widget_get_style_context (text_view), GTK_STATE_FLAG_NORMAL, &foreground);
    g_object_set (widget->current_tag, "foreground-rgba", &foreground, NULL);
    foreground.alpha = 0.4;
    g_object_set (widget->dim_tag, "foreground-rgba", &foreground, NULL);
}

static void lrc_widget_destroy (ddb_gtkui_widget_t *base) {
    lrc_widget_t *widget = (lrc_widget_t *)base;
    if (widget->timer_id) {
        g_source_remove (widget->timer_id);
        widget->timer_id = 0;
    }
    free_lines (widget);
    free (widget->track_uri);
    free (widget->lyrics_path);
}

static ddb_gtkui_widget_t *lrc_widget_create (void) {
    lrc_widget_t *widget = calloc (1, sizeof (lrc_widget_t));
    widget->base.widget = gtk_event_box_new ();
    widget->base.destroy = lrc_widget_destroy;
    widget->current_index = -1;

    GtkWidget *scrolled_window = gtk_scrolled_window_new (NULL, NULL);
    gtk_scrolled_window_set_policy (GTK_SCROLLED_WINDOW (scrolled_window), GTK_POLICY_NEVER, GTK_POLICY_AUTOMATIC);
    widget->text_view = gtk_text_view_new ();
    GtkTextView *text_view = GTK_TEXT_VIEW (widget->text_view);
    gtk_text_view_set_editable (text_view, FALSE);
    gtk_text_view_set_cursor_visible (text_view, FALSE);
    gtk_text_view_set_wrap_mode (text_view, GTK_WRAP_WORD_CHAR);
    gtk_text_view_set_justification (text_view, GTK_JUSTIFY_CENTER);
    gtk_text_view_set_pixels_above_lines (text_view, 3);
    gtk_text_view_set_pixels_below_lines (text_view, 3);
    gtk_text_view_set_left_margin (text_view, 12);
    gtk_text_view_set_right_margin (text_view, 12);
    gtk_text_view_set_top_margin (text_view, 12);
    gtk_text_view_set_bottom_margin (text_view, 12);

    widget->buffer = gtk_text_view_get_buffer (text_view);
    widget->dim_tag = gtk_text_buffer_create_tag (widget->buffer, "dim", NULL);
    /* The current line differs only in color, so text never changes size or re-wraps while following along. */
    widget->current_tag = gtk_text_buffer_create_tag (widget->buffer, "current", NULL);
    GtkTextIter start;
    gtk_text_buffer_get_start_iter (widget->buffer, &start);
    widget->current_mark = gtk_text_buffer_create_mark (widget->buffer, "current", &start, TRUE);
    g_signal_connect (widget->text_view, "style-updated", G_CALLBACK (on_style_updated), widget);

    gtk_container_add (GTK_CONTAINER (scrolled_window), widget->text_view);
    gtk_container_add (GTK_CONTAINER (widget->base.widget), scrolled_window);
    gtk_widget_show_all (widget->base.widget);
    on_style_updated (widget->text_view, widget);
    gtkui_plugin->w_override_signals (widget->base.widget, widget);

    widget->timer_id = g_timeout_add (TICK_MILLISECONDS, on_tick, widget);
    return (ddb_gtkui_widget_t *)widget;
}

/* ---------- plugin ---------- */

static int lrc_viewer_connect (void) {
    gtkui_plugin = (ddb_gtkui_t *)deadbeef->plug_get_for_id (DDB_GTKUI_PLUGIN_ID);
    if (!gtkui_plugin || gtkui_plugin->gui.plugin.version_major != DDB_GTKUI_API_VERSION_MAJOR) {
        return -1;
    }
    gtkui_plugin->w_reg_widget ("LRC Viewer", 0, lrc_widget_create, WIDGET_TYPE, NULL);
    return 0;
}

static int lrc_viewer_disconnect (void) {
    if (gtkui_plugin) {
        gtkui_plugin->w_unreg_widget (WIDGET_TYPE);
    }
    return 0;
}

static DB_misc_t plugin = {
    .plugin.api_vmajor = 1,
    .plugin.api_vminor = 16,
    .plugin.version_major = 1,
    .plugin.version_minor = 0,
    .plugin.type = DB_PLUGIN_MISC,
    .plugin.id = "lrc_viewer_gtk3",
    .plugin.name = "LRC Viewer",
    .plugin.descr = "Shows the .lrc file next to the playing track, synced when it has timestamps.\n"
                    "Read-only: never writes tags or files and never goes online.\n"
                    "Add it with View > Design Mode.",
    .plugin.copyright = "MIT License, Copyright (c) 2026 Joe Eager",
    .plugin.website = "https://github.com/cheese-greater/deadbeef-lrc-viewer",
    .plugin.connect = lrc_viewer_connect,
    .plugin.disconnect = lrc_viewer_disconnect,
};

DB_plugin_t *lrc_viewer_gtk3_load (DB_functions_t *api) {
    deadbeef = api;
    return DB_PLUGIN (&plugin);
}
