import { onBeforeUnmount, onMounted, ref, watch, type Ref, type WatchSource } from "vue";

/** Load data now, again when `deps` change, and every `refreshMinutes` while the page is visible. */
export function useData<T>(load: () => Promise<T>, deps: WatchSource[] = [], refreshMinutes = 5) {
  const data = ref<T | null>(null) as Ref<T | null>;
  const error = ref<string | null>(null);
  const loading = ref(true);
  let seq = 0;

  async function reload() {
    const mine = ++seq;
    loading.value = data.value === null;
    try {
      const value = await load();
      if (mine !== seq) return;
      data.value = value;
      error.value = null;
    } catch (e) {
      if (mine !== seq) return;
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      if (mine === seq) loading.value = false;
    }
  }

  let timer: number | undefined;
  const onVisible = () => {
    if (document.visibilityState === "visible") void reload();
  };
  onMounted(() => {
    void reload();
    timer = window.setInterval(() => document.visibilityState === "visible" && void reload(), refreshMinutes * 60000);
    document.addEventListener("visibilitychange", onVisible);
  });
  onBeforeUnmount(() => {
    window.clearInterval(timer);
    document.removeEventListener("visibilitychange", onVisible);
  });
  if (deps.length) watch(deps, () => void reload());

  return { data, error, loading, reload };
}
