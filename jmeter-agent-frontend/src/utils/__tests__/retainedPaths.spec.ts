import { describe, expect, it } from 'vitest'
import { retainedFilePaths } from '../retainedPaths'

describe('retainedFilePaths', () => {
  it('keeps only nonempty path strings from a delete response', () => {
    expect(retainedFilePaths({ retained_paths: ['/legacy/kept.jmx', '', 1] })).toEqual(['/legacy/kept.jmx'])
    expect(retainedFilePaths({})).toEqual([])
    expect(retainedFilePaths(undefined)).toEqual([])
  })
})
