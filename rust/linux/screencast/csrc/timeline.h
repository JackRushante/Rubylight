/* PipeWire explicit sync. The acquire and release syncobjs trail the pixel
 * planes. Keep their imports for the buffer's lifetime, even across a format
 * change. Older PipeWire headers build the implicit-fence path alone. */
#ifndef RL_TIMELINE_H
#define RL_TIMELINE_H
#include <xf86drm.h>
#include <stdbool.h>
#include <time.h>

/* A producer that marks a release as unscheduled can take back a buffer nobody read. KWin never
 * sets the mark, and does not draw into a buffer again whose release point stays open: after three
 * such pictures its cast stood still. */
bool rl_cast_signals(bool read, bool unscheduled) { return read || !unscheduled; }

#if defined(SPA_META_SYNC_TIMELINE_UNSCHEDULED_RELEASE) && defined(DRM_CAP_SYNCOBJ_TIMELINE)
#define RL_TIMELINE
struct timeline {
	int drm;
	uint32_t acquire, release;
	uint64_t point;
	bool read;
};

static int open_timeline(int node)
{
	uint64_t supported = 0;
	if (node < 0 || drmGetCap(node, DRM_CAP_SYNCOBJ_TIMELINE, &supported) || !supported) return -1;
	return fcntl(node, F_DUPFD_CLOEXEC, 3);
}
static void close_timeline(struct timeline *t)
{
	if (t->drm < 0) return;
	if (t->acquire) drmSyncobjDestroy(t->drm, t->acquire);
	if (t->release) drmSyncobjDestroy(t->drm, t->release);
	close(t->drm);
}
static struct spa_meta_sync_timeline *points(struct spa_buffer *b)
{
	return spa_buffer_find_meta_data(b, SPA_META_SyncTimeline, sizeof(struct spa_meta_sync_timeline));
}
static bool import_timeline(struct timeline *t, int node, struct spa_buffer *b)
{
	if (!points(b)) return true;
	if (node < 0 || b->n_datas < 3) return false;
	const struct spa_data *sync = &b->datas[b->n_datas - 2];
	if (sync[0].type != SPA_DATA_SyncObj || sync[1].type != SPA_DATA_SyncObj) return false;
	t->drm = fcntl(node, F_DUPFD_CLOEXEC, 3);
	return t->drm >= 0 &&
		!drmSyncobjFDToHandle(t->drm, (int)sync[0].fd, &t->acquire) &&
		!drmSyncobjFDToHandle(t->drm, (int)sync[1].fd, &t->release);
}
/* Called once by the first reader, never on the PipeWire loop. */
static int wait_timeline(struct timeline *t)
{
	if (t->drm < 0) return 0;
	struct timespec now;
	if (clock_gettime(CLOCK_MONOTONIC, &now)) return -errno;
	/* As long as `Frame::wait_drawn` waits for a buffer without a timeline. */
	int64_t until = (int64_t)(now.tv_sec + 1) * 1000000000 + now.tv_nsec;
	int result;
	do result = drmSyncobjTimelineWait(t->drm, &t->acquire, &t->point, 1, until,
		DRM_SYNCOBJ_WAIT_FLAGS_WAIT_FOR_SUBMIT, NULL);
	while (result == -EINTR);
	if (result) return result;
	t->read = true;
	return 1;
}
/* Nobody reads the buffer any more. */
static bool release_timeline(struct timeline *t, struct spa_buffer *b)
{
	const bool read = t->read;
	t->read = false;
	if (t->drm < 0) return true;
	struct spa_meta_sync_timeline *meta = points(b);
	if (!meta) return !read;
	if (!rl_cast_signals(read, meta->flags & SPA_META_SYNC_TIMELINE_UNSCHEDULED_RELEASE)) return true;
	if (drmSyncobjTimelineSignal(t->drm, &t->release, &meta->release_point, 1)) return false;
	meta->flags &= ~SPA_META_SYNC_TIMELINE_UNSCHEDULED_RELEASE;
	return true;
}
#endif
#endif
