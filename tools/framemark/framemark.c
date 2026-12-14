// framemark: implicit Vulkan layer that records every vkQueuePresentKHR. Enabled by FRAMEMARK=1
// (see the manifest written by build.sh). Two outputs:
//  - frame log: /dev/shm/framemark-<pid>.bin, a ring of CLOCK_BOOTTIME timestamps (= Perfetto
//    trace time) written with plain stores. /dev/shm is shared with Steam's container; read it
//    with extract.py.
//  - trace_marker: atrace-style "B|tgid|frame N" ... "E|tgid", shown as "frame N" slices with
//    ftrace/print enabled. Only outside Steam's container, which mounts /sys read-only.
//
// The loader ABI types below mirror vk_layer.h (loader-layer interface v2), so no Vulkan
// headers are needed. Dispatchable handles are pointers whose first word is the loader's
// dispatch table; that word is used as the lookup key (queues share their device's key,
// physical devices their instance's).
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define EXPORT __attribute__((visibility("default")))

typedef int32_t VkResult;
#define VK_SUCCESS 0
#define VK_ERROR_INITIALIZATION_FAILED (-3)
typedef void *VkInstance, *VkPhysicalDevice, *VkDevice, *VkQueue;
typedef void (*PFN_vkVoidFunction)(void);
typedef PFN_vkVoidFunction (*PFN_vkGetInstanceProcAddr)(VkInstance, const char *);
typedef PFN_vkVoidFunction (*PFN_vkGetDeviceProcAddr)(VkDevice, const char *);
typedef VkResult (*PFN_vkCreateInstance)(const void *, const void *, VkInstance *);
typedef void (*PFN_vkDestroyInstance)(VkInstance, const void *);
typedef VkResult (*PFN_vkCreateDevice)(VkPhysicalDevice, const void *, const void *, VkDevice *);
typedef void (*PFN_vkDestroyDevice)(VkDevice, const void *);
typedef VkResult (*PFN_vkQueuePresentKHR)(VkQueue, const void *);

// VkLayerInstanceCreateInfo / VkLayerDeviceCreateInfo with function == VK_LAYER_LINK_INFO
#define STYPE_LOADER_INSTANCE_CREATE_INFO 47
#define STYPE_LOADER_DEVICE_CREATE_INFO 48
#define LAYER_LINK_INFO 0
typedef struct InstanceLink {
	struct InstanceLink *next;
	PFN_vkGetInstanceProcAddr gipa;
	void *gpdpa;
} InstanceLink;
typedef struct DeviceLink {
	struct DeviceLink *next;
	PFN_vkGetInstanceProcAddr gipa;
	PFN_vkGetDeviceProcAddr gdpa;
} DeviceLink;
typedef struct LayerCreateInfo {
	int32_t sType;
	const struct LayerCreateInfo *pNext;
	int32_t function;
	void *link; // u.pLayerInfo
} LayerCreateInfo;

// VkNegotiateLayerInterface
typedef struct {
	int32_t sType; // LAYER_NEGOTIATE_INTERFACE_STRUCT
	void *pNext;
	uint32_t version;
	PFN_vkGetInstanceProcAddr gipa;
	PFN_vkGetDeviceProcAddr gdpa;
	void *gpdpa;
} NegotiateLayerInterface;

#define MAXOBJ 16
static struct {
	void *key;
	VkInstance handle;
	PFN_vkGetInstanceProcAddr gipa;
	PFN_vkDestroyInstance destroy;
} inst[MAXOBJ];
static struct {
	void *key;
	PFN_vkGetDeviceProcAddr gdpa;
	PFN_vkQueuePresentKHR present;
	PFN_vkDestroyDevice destroy;
} dev[MAXOBJ];
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;

static void *key_of(const void *h) { return *(void *const *)h; }

static int inst_find(void *key)
{
	for (int i = 0; i < MAXOBJ; i++)
		if (inst[i].key == key)
			return i;
	return -1;
}

static int dev_find(void *key)
{
	for (int i = 0; i < MAXOBJ; i++)
		if (dev[i].key == key)
			return i;
	return -1;
}

static LayerCreateInfo *find_link(const void *ci, int32_t stype)
{
	for (const LayerCreateInfo *p = ((const LayerCreateInfo *)ci)->pNext; p; p = p->pNext)
		if (p->sType == stype && p->function == LAYER_LINK_INFO)
			return (LayerCreateInfo *)p;
	return NULL;
}

// ---------------------------------------------------------------- frame log

// Layout read by extract.py: 64-byte header, then cap records. Slot of frame n is (n - 1) % cap.
#define LOG_MAGIC "FRMARK01"
#define LOG_CAP (1u << 19) // ~45 min at 190 FPS, at most 12 MiB of tmpfs
typedef struct {
	uint64_t frame; // 1-based present count; written last, 0 while the slot is being filled
	uint64_t begin_ns; // CLOCK_BOOTTIME at vkQueuePresentKHR entry
	uint32_t dur_ns; // time in the call (layers below + driver)
	uint32_t tid;
} Record;
typedef struct {
	char magic[8];
	uint32_t rec_size;
	uint32_t cap;
	int32_t pid;
	char pad[44];
} LogHeader;
_Static_assert(sizeof(LogHeader) == 64 && sizeof(Record) == 24, "log layout");

static uint64_t frame; // presents so far
static Record *log_rec;
static int log_tried;

static void log_open(void)
{
	const char *dir = getenv("FRAMEMARK_DIR");
	size_t size = sizeof(LogHeader) + (size_t)LOG_CAP * sizeof(Record);
	char path[256];
	LogHeader *h;
	int fd;

	pthread_mutex_lock(&lock);
	if (log_tried) {
		pthread_mutex_unlock(&lock);
		return;
	}
	log_tried = 1;
	snprintf(path, sizeof(path), "%s/framemark-%d.bin", dir && *dir ? dir : "/dev/shm", getpid());
	fd = open(path, O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
	h = MAP_FAILED;
	if (fd >= 0 && !ftruncate(fd, size))
		h = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (h == MAP_FAILED) {
		fprintf(stderr, "framemark: pid %d cannot create %s (%s)\n", getpid(), path, strerror(errno));
	} else {
		memcpy(h->magic, LOG_MAGIC, 8);
		h->rec_size = sizeof(Record);
		h->cap = LOG_CAP;
		h->pid = getpid();
		__atomic_store_n(&log_rec, (Record *)(h + 1), __ATOMIC_RELEASE);
		fprintf(stderr, "framemark: pid %d logging frames to %s\n", getpid(), path);
	}
	if (fd >= 0)
		close(fd);
	pthread_mutex_unlock(&lock);
}

static uint64_t now_ns(void)
{
	struct timespec t;

	clock_gettime(CLOCK_BOOTTIME, &t);
	return (uint64_t)t.tv_sec * 1000000000u + t.tv_nsec;
}

static void log_frame(uint64_t n, uint64_t begin, uint64_t end)
{
	static __thread uint32_t tid;
	Record *r = __atomic_load_n(&log_rec, __ATOMIC_ACQUIRE);

	if (!r)
		return;
	if (!tid)
		tid = syscall(SYS_gettid);
	r += (n - 1) % LOG_CAP;
	__atomic_store_n(&r->frame, 0, __ATOMIC_RELAXED);
	r->begin_ns = begin;
	r->dur_ns = end - begin;
	r->tid = tid;
	__atomic_store_n(&r->frame, n, __ATOMIC_RELEASE);
}

// ---------------------------------------------------------------- trace_marker

static int marker_fd = -1;
static time_t marker_retry; // CLOCK_MONOTONIC seconds of the next open attempt
static int marker_errno;

// Opened lazily and retried every second, so permission granted after the game started still works.
static int marker_get(void)
{
	static const char *paths[] = { "/sys/kernel/tracing/trace_marker",
				       "/sys/kernel/debug/tracing/trace_marker" };
	int fd = __atomic_load_n(&marker_fd, __ATOMIC_ACQUIRE);
	struct timespec now;

	if (fd >= 0)
		return fd;
	clock_gettime(CLOCK_MONOTONIC, &now);
	if (now.tv_sec < __atomic_load_n(&marker_retry, __ATOMIC_RELAXED))
		return -1;
	pthread_mutex_lock(&lock);
	if (marker_fd < 0 && now.tv_sec >= marker_retry) {
		int err = 0;
		for (int i = 0; i < 2 && marker_fd < 0; i++) {
			fd = open(paths[i], O_WRONLY | O_CLOEXEC);
			if (fd >= 0)
				__atomic_store_n(&marker_fd, fd, __ATOMIC_RELEASE);
			else if (!err || err == ENOENT)
				err = errno; // first error other than ENOENT
		}
		if (marker_fd >= 0)
			fprintf(stderr, "framemark: pid %d writing frame markers\n", getpid());
		else if (err != marker_errno)
			fprintf(stderr, "framemark: pid %d cannot open trace_marker (%s), retrying every 1s\n",
				getpid(), strerror(err));
		marker_errno = err;
		__atomic_store_n(&marker_retry, now.tv_sec + 1, __ATOMIC_RELAXED);
	}
	fd = marker_fd;
	pthread_mutex_unlock(&lock);
	return fd;
}

// Write errors are ignored: the kernel returns EBADF while the ring buffer is off.
static void marker_write(int fd, const char *buf, int len)
{
	if (fd >= 0 && len > 0)
		(void)!write(fd, buf, len);
}

// ---------------------------------------------------------------- hooks

static VkResult fm_QueuePresentKHR(VkQueue queue, const void *info)
{
	PFN_vkQueuePresentKHR next;
	uint64_t n, begin;
	char buf[64];
	int fd, i;
	VkResult r;

	pthread_mutex_lock(&lock);
	i = dev_find(key_of(queue));
	next = i >= 0 ? dev[i].present : NULL;
	pthread_mutex_unlock(&lock);
	if (!next)
		return VK_ERROR_INITIALIZATION_FAILED;

	begin = now_ns();
	n = __atomic_add_fetch(&frame, 1, __ATOMIC_RELAXED);
	fd = marker_get();
	marker_write(fd, buf, snprintf(buf, sizeof(buf), "B|%d|frame %llu", getpid(), (unsigned long long)n));
	r = next(queue, info);
	marker_write(fd, buf, snprintf(buf, sizeof(buf), "E|%d", getpid()));
	log_frame(n, begin, now_ns());
	return r;
}

static VkResult fm_CreateInstance(const void *ci, const void *alloc, VkInstance *out)
{
	LayerCreateInfo *li = find_link(ci, STYPE_LOADER_INSTANCE_CREATE_INFO);
	PFN_vkGetInstanceProcAddr gipa;
	PFN_vkCreateInstance create;
	VkResult r;
	int i;

	if (!li)
		return VK_ERROR_INITIALIZATION_FAILED;
	gipa = ((InstanceLink *)li->link)->gipa;
	li->link = ((InstanceLink *)li->link)->next;
	create = (PFN_vkCreateInstance)gipa(NULL, "vkCreateInstance");
	r = create(ci, alloc, out);
	if (r != VK_SUCCESS)
		return r;

	pthread_mutex_lock(&lock);
	i = inst_find(NULL);
	if (i >= 0) {
		inst[i].key = key_of(*out);
		inst[i].handle = *out;
		inst[i].gipa = gipa;
		inst[i].destroy = (PFN_vkDestroyInstance)gipa(*out, "vkDestroyInstance");
	}
	pthread_mutex_unlock(&lock);
	if (i < 0)
		fprintf(stderr, "framemark: too many instances\n");
	return VK_SUCCESS;
}

static void fm_DestroyInstance(VkInstance instance, const void *alloc)
{
	PFN_vkDestroyInstance destroy = NULL;
	int i;

	if (!instance)
		return;
	pthread_mutex_lock(&lock);
	i = inst_find(key_of(instance));
	if (i >= 0) {
		destroy = inst[i].destroy;
		inst[i].key = NULL;
	}
	pthread_mutex_unlock(&lock);
	if (destroy)
		destroy(instance, alloc);
}

static VkResult fm_CreateDevice(VkPhysicalDevice pd, const void *ci, const void *alloc, VkDevice *out)
{
	LayerCreateInfo *li = find_link(ci, STYPE_LOADER_DEVICE_CREATE_INFO);
	PFN_vkGetInstanceProcAddr gipa;
	PFN_vkGetDeviceProcAddr gdpa;
	PFN_vkCreateDevice create;
	VkInstance instance = NULL;
	VkResult r;
	int i;

	if (!li)
		return VK_ERROR_INITIALIZATION_FAILED;
	gipa = ((DeviceLink *)li->link)->gipa;
	gdpa = ((DeviceLink *)li->link)->gdpa;
	li->link = ((DeviceLink *)li->link)->next;

	pthread_mutex_lock(&lock);
	i = inst_find(key_of(pd));
	if (i >= 0)
		instance = inst[i].handle;
	pthread_mutex_unlock(&lock);
	create = (PFN_vkCreateDevice)gipa(instance, "vkCreateDevice");
	r = create(pd, ci, alloc, out);
	if (r != VK_SUCCESS)
		return r;

	pthread_mutex_lock(&lock);
	i = dev_find(NULL);
	if (i >= 0) {
		dev[i].key = key_of(*out);
		dev[i].gdpa = gdpa;
		dev[i].present = (PFN_vkQueuePresentKHR)gdpa(*out, "vkQueuePresentKHR");
		dev[i].destroy = (PFN_vkDestroyDevice)gdpa(*out, "vkDestroyDevice");
	}
	pthread_mutex_unlock(&lock);
	if (i < 0)
		fprintf(stderr, "framemark: too many devices\n");
	log_open();
	marker_get();
	return VK_SUCCESS;
}

static void fm_DestroyDevice(VkDevice device, const void *alloc)
{
	PFN_vkDestroyDevice destroy = NULL;
	int i;

	if (!device)
		return;
	pthread_mutex_lock(&lock);
	i = dev_find(key_of(device));
	if (i >= 0) {
		destroy = dev[i].destroy;
		dev[i].key = NULL;
	}
	pthread_mutex_unlock(&lock);
	if (destroy)
		destroy(device, alloc);
}

EXPORT PFN_vkVoidFunction fm_GetDeviceProcAddr(VkDevice device, const char *name);

static PFN_vkVoidFunction device_hook(const char *name)
{
	if (!strcmp(name, "vkGetDeviceProcAddr"))
		return (PFN_vkVoidFunction)fm_GetDeviceProcAddr;
	if (!strcmp(name, "vkDestroyDevice"))
		return (PFN_vkVoidFunction)fm_DestroyDevice;
	if (!strcmp(name, "vkQueuePresentKHR"))
		return (PFN_vkVoidFunction)fm_QueuePresentKHR;
	return NULL;
}

EXPORT PFN_vkVoidFunction fm_GetDeviceProcAddr(VkDevice device, const char *name)
{
	PFN_vkGetDeviceProcAddr next = NULL;
	PFN_vkVoidFunction hook = device_hook(name);
	int i;

	pthread_mutex_lock(&lock);
	i = device ? dev_find(key_of(device)) : -1;
	if (i >= 0)
		next = dev[i].gdpa;
	pthread_mutex_unlock(&lock);
	if (!next)
		return hook;
	// Hook vkQueuePresentKHR only when the device below exposes it (swapchain enabled).
	if (!strcmp(name, "vkQueuePresentKHR"))
		return next(device, name) ? hook : NULL;
	return hook ? hook : next(device, name);
}

EXPORT PFN_vkVoidFunction fm_GetInstanceProcAddr(VkInstance instance, const char *name)
{
	PFN_vkGetInstanceProcAddr next = NULL;
	PFN_vkVoidFunction hook;
	int i;

	if (!strcmp(name, "vkGetInstanceProcAddr"))
		return (PFN_vkVoidFunction)fm_GetInstanceProcAddr;
	if (!strcmp(name, "vkCreateInstance"))
		return (PFN_vkVoidFunction)fm_CreateInstance;
	if (!strcmp(name, "vkDestroyInstance"))
		return (PFN_vkVoidFunction)fm_DestroyInstance;
	if (!strcmp(name, "vkCreateDevice"))
		return (PFN_vkVoidFunction)fm_CreateDevice;
	hook = device_hook(name);
	if (hook)
		return hook;
	if (!instance)
		return NULL;
	pthread_mutex_lock(&lock);
	i = inst_find(key_of(instance));
	if (i >= 0)
		next = inst[i].gipa;
	pthread_mutex_unlock(&lock);
	return next ? next(instance, name) : NULL;
}

EXPORT VkResult vkNegotiateLoaderLayerInterfaceVersion(NegotiateLayerInterface *v)
{
	if (!v || v->sType != 1)
		return VK_ERROR_INITIALIZATION_FAILED;
	if (v->version >= 2) {
		v->version = 2;
		v->gipa = fm_GetInstanceProcAddr;
		v->gdpa = fm_GetDeviceProcAddr;
		v->gpdpa = NULL;
	}
	return VK_SUCCESS;
}
