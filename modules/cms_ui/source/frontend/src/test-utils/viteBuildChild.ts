/**
 * The one way a test runs `vite build` as a child process.
 *
 * Every test that builds the app (connectedServicesBundleHygiene.test.ts, publicAssets.test.ts) must call
 * `runViteBuild`, which sets the child's heap. Two ways the build died on the shared runner's default size:small
 * (1 CPU, 2 GB for the job; the two jobs now ask for size:medium, 8 GB):
 * - Node's default heap there is ~970 MB (Node 22 takes about half the container limit), and the build needs more
 *   (3093 modules, 1.73 GB max RSS on a laptop): `Reached heap limit` (CI job 38071350; the v0.6.2 tag pipeline's
 *   cms-ui-vitest shard).
 * - A 4096 MB heap in that container lets V8 grow past the container limit, and the kernel kills the child
 *   (`Killed`, exit 137; replayed in node:22.12.0-slim with --memory=2g). That is the cms-ui-bundle-hygiene stall.
 * So the heap is 4096 MB, capped at 65% of the container's memory limit or the machine's memory, whichever is
 * smaller. With 2 GB that is 1331 MB; from about 6.2 GB up it is 4096 MB.
 * The guard test `viteBuildChild.test.ts` fails if a test file spawns `vite build` without this helper.
 * See issues/2026-12-24-test-vite-build-heap/.
 */
import { execFileSync } from 'node:child_process';
import * as os from 'node:os';

/** Heap, in MB, the build child gets when there is no container limit. */
export const BUILD_HEAP_MB = 4096;

/** Share of the container's memory limit the child's heap may take (the rest: V8 overhead, the vitest parent). */
export const CONTAINER_HEAP_SHARE = 0.65;

/** Default limit on the build child, in ms (10 min). */
export const DEFAULT_BUILD_TIMEOUT_MS = 600_000;

/** The heap the child gets, and whether a container limit set it. */
export interface BuildHeap {
  heapMb: number;
  capped: boolean;
}

/**
 * Limit on the `vite build` child, in ms: `raw` (normally `BUNDLE_BUILD_TIMEOUT_MS`) if it is a positive integer,
 * else 10 min. The build takes ~22 s on a laptop; CI job 38131772 hit 10 min while rendering chunks, so the
 * `cms-ui-bundle-hygiene` job sets 45 min.
 */
export function buildTimeoutMs(raw: string | undefined): number {
  const n = Number(raw);
  return Number.isInteger(n) && n > 0 ? n : DEFAULT_BUILD_TIMEOUT_MS;
}

/**
 * The child's heap from the container memory limit in bytes (`process.constrainedMemory()`; 0 or a huge value when
 * there is none, as on macOS or in Docker without `--memory`) and the machine's memory (`os.totalmem()`): the smaller
 * of 4096 MB and 65% of whichever of the two is smaller. Capped means the 65% figure is below 4096 MB.
 */
export function buildHeap(constrainedBytes: number, totalBytes: number): BuildHeap {
  const limits = [constrainedBytes, totalBytes].filter((b) => Number.isFinite(b) && b > 0);
  if (limits.length === 0) return { heapMb: BUILD_HEAP_MB, capped: false };
  const cap = Math.floor((Math.min(...limits) / 1048576) * CONTAINER_HEAP_SHARE);
  return cap < BUILD_HEAP_MB ? { heapMb: cap, capped: true } : { heapMb: BUILD_HEAP_MB, capped: false };
}

/** `buildHeap` for this process. */
export function currentBuildHeap(): BuildHeap {
  const constrained = typeof process.constrainedMemory === 'function' ? Number(process.constrainedMemory()) : 0;
  return buildHeap(constrained, os.totalmem());
}

/**
 * `NODE_OPTIONS` for the build child: the inherited value with `--max-old-space-size=<heapMb>` appended (Node applies
 * the last occurrence). Without a container cap, an inherited heap at least as large is kept unchanged. With a cap,
 * any other inherited heap is overridden, because a larger one gets the child killed. Both `--flag=N` and
 * `--flag N` forms, with `-` or `_`, count.
 */
export function buildChildNodeOptions(inherited: string | undefined, heap: BuildHeap = currentBuildHeap()): string {
  const current = (inherited ?? '').trim();
  const sizes = [...current.matchAll(/--max[-_]old[-_]space[-_]size(?:=|\s+)(\d+)/g)];
  const effective = sizes.length ? Number(sizes[sizes.length - 1][1]) : 0;
  if (heap.capped ? effective === heap.heapMb : effective >= heap.heapMb) return current;
  const flag = `--max-old-space-size=${heap.heapMb}`;
  return current ? `${current} ${flag}` : flag;
}

/** Environment for the build child: the caller's environment with the heap applied to `NODE_OPTIONS`. */
export function buildChildEnv(base: NodeJS.ProcessEnv = process.env, heap: BuildHeap = currentBuildHeap()): NodeJS.ProcessEnv {
  return { ...base, NODE_OPTIONS: buildChildNodeOptions(base.NODE_OPTIONS, heap) };
}

/**
 * Run `npx vite build <extraArgs>` in `cwd` with the heap applied. Throws (as `execFileSync` does) when the build
 * fails or times out; the error carries `stdout`/`stderr`.
 */
export function runViteBuild(cwd: string, extraArgs: string[] = [], timeoutMs: number = DEFAULT_BUILD_TIMEOUT_MS): string {
  return execFileSync('npx', ['vite', 'build', ...extraArgs], {
    cwd,
    env: buildChildEnv(),
    stdio: 'pipe',
    timeout: timeoutMs,
    encoding: 'utf8',
  });
}
