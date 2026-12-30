/**
 * What a completed generation says about its dry run, for the two pages that
 * read one: the Generate page's log and the Tests page's Update dialog.
 */

/**
 * The sentence for a test nobody checked; null when dryrun_status is anything
 * but 'unverified' or 'skipped'. A test that failed the check never gets here:
 * the server ends that generation with an error.
 *
 * Plain words only, and no cause: the reason is in the server's log.
 */
export function notCheckedLine(data: { dryrun_status?: unknown }): string | null {
  return data.dryrun_status === 'unverified' || data.dryrun_status === 'skipped'
    ? 'This test was not checked. Run it to see whether it works.'
    : null
}
