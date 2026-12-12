/** Paths a successful delete left on disk. Empty when the response did not report any. */
export function retainedFilePaths(data: { retained_paths?: unknown } | null | undefined): string[] {
  const paths = data?.retained_paths
  if (!Array.isArray(paths)) return []
  return paths.filter((item): item is string => typeof item === 'string' && item.length > 0)
}
