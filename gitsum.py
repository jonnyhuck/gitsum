"""
* GitSum(mary) provides a simple summary of the commit history of a git repo. It is primarily 
*   intended to support marking for my programming courses.
* 
* Local or remote repos can be analysed, local repos will be read directly, whereas remotes 
*   will be cloned into a temporary directory for analysis.
*
* Remote URLs can be in the form https://... or git@...
*
* @author jonnyhuck
"""

from git import Repo
from re import search
from pathlib import Path
from datetime import datetime
from statistics import mean, median, stdev
from os.path import exists, basename
from tempfile import TemporaryDirectory
from git.exc import GitCommandError, InvalidGitRepositoryError


def count_lines_in_head(repo, extensions=[".py", ".R"]):
    """
    * Count the total number of lines across all tracked files at HEAD.
    """
    total = 0
    tree = repo.head.commit.tree
    
    # walk through the tree
    for blob in tree.traverse():
        
        # it's a file
        if blob.type == "blob":  
            
            # limit to desired file extensions only
            if blob.path[-3:] not in extensions:
                continue

            try:
                # decode file contents (skip binaries)
                data = blob.data_stream.read().decode("utf-8", errors="ignore")
                
                # count the lines
                total += len(data.splitlines())
            
            # skip if unreadable
            except Exception:
                continue  
    return total


def longest_burst(commits_info, burst_secs):
    """
    * Find the longest run of consecutive commits that are each < burst_secs after the previous one
    """
    best, run = [], []
    for c in commits_info:
        if run and c['gap_secs'] is not None and 0 <= c['gap_secs'] < burst_secs:
            run.append(c)
        else:
            run = [c]
        if len(run) > len(best):
            best = list(run)
    return best


def rewrite_events(commits_info, window_secs=60):
    """
    * Group rewritten commits into the operations (rebase / cherry-pick / amend) that produced them,
    *   i.e. runs of rewritten commits whose committer dates are < window_secs apart
    """
    groups = []
    for c in sorted((c for c in commits_info if c['rewritten']), key=lambda c: c['committed']):
        if groups and (c['committed'] - groups[-1][-1]['committed']).total_seconds() < window_secs:
            groups[-1].append(c)
        else:
            groups.append([c])
    return groups


def get_report(url, repo, interval_mins=120, burst_secs=60, max_msg_rate=10, rewrite_secs=60, day_offset=0, max_gap_cv=0.2):
    """
    * Produce a summary report for a repo object
    *
    * day_offset:   number of days to subtract from the reported timespan (never goes below 0)
    * burst_secs:   commits closer together than this (by author date) count as a burst
    * max_gap_cv:   bursts with gap coefficient of variation (std / mean) below this are flagged
    *                as script-like (people work irregularly, scripts don't)
    * max_msg_rate: max plausible commit message typing speed (chars/sec, 10 ~= 120 wpm)
    * rewrite_secs: author and committer dates further apart than this mean history was rewritten
    *                (rebase / cherry-pick / amend / scripted replay of commits)
    """
    # init empty message
    msg = []

    # loop through the commits in reverse (so oldest to newest)
    total_times = []
    missing_times = 0
    commits_info = []
    active_dates = set()
    last_author_date = None
    for commit in repo.iter_commits("HEAD", reverse=True):

        # log commit date
        active_dates.add(datetime.fromtimestamp(commit.authored_date).date())

        # catch commits with no parent (should just be first one)
        parent = commit.parents[0] if commit.parents else None
        try:
            # diff against parent
            diffs = parent.diff(commit, create_patch=True) if parent else []
        except Exception as e:
            msg += f"\nSkipping commit {commit.hexsha} due to diff error: {e}"
            continue

        # check each line in the diff
        added, deleted = 0, 0
        for d in diffs:
            patch = d.diff.decode('utf-8', errors='ignore').splitlines()
            for line in patch:

                # ignore metadata
                if line.startswith('+++') or line.startswith('---'):
                    continue
                
                # count insertions
                elif line.startswith('+'):
                    added += 1
                
                # count deletions
                elif line.startswith('-'):
                    deleted += 1

        # get commit date - use author date (when the change was made), as committer date is reset
        #  by rebases / cherry-picks, which would make genuine work look like it all happened at once
        commit_date = datetime.fromtimestamp(commit.authored_date)
        gap_secs = (commit_date - last_author_date).total_seconds() if last_author_date else None
        mins_between = gap_secs / 60 if gap_secs is not None else -1
        last_author_date = commit_date

        # add warning flags for short gaps between commits
        if 0 <= mins_between < 2:    # < 2 mins
            bang = "!!!"
        elif 0 <= mins_between < 5:  # < 5 mins
            bang = "!!"
        elif 0 <= mins_between < 10: # < 10 mins
            bang = "!"
        else:
            bang = ""

        # writing speed (if less than specified interval between commits)
        #  same-second commits are treated as 1 second apart, so they show as very fast rather than 0
        if 0 <= mins_between < interval_mins:
            total_times.append(mins_between)
            lines_min = added / max(mins_between, 1 / 60)
        else:
            missing_times += 1
            lines_min = 0

        # how fast would the commit message have to be typed? (only meaningful within a session)
        message = commit.message.strip()
        if 0 <= mins_between < interval_mins:
            msg_rate = len(message) / max(gap_secs, 1)
        else:
            msg_rate = 0

        # flags: R = history rewritten, M = message typed implausibly fast
        rewritten = abs(commit.committed_date - commit.authored_date) > rewrite_secs
        flags = ("R" if rewritten else "") + ("M" if msg_rate > max_msg_rate else "")

        # print details for this commit
        msg.append(f"\n {commit_date.strftime('%Y-%m-%d %H:%M:%S')} {commit.hexsha[:7]} ({lines_min:<4.1f} l/min) {bang:<3} {flags:<2} +{added:<4} -{deleted:<4} {f'({added - deleted})':<6} {message}")

        # store details for this commit
        commits_info.append({
            'commit': commit.hexsha,
            'date': commit_date,
            'committed': datetime.fromtimestamp(commit.committed_date),
            'gap_secs': gap_secs,
            'msg_rate': msg_rate,
            'rewritten': rewritten,
            'added': added,
            'deleted': deleted,
            'lines_per_min': lines_min
        })
    
    # reverse the message (because we constructed it backwards)
    msg.append(f"\n\nTimeline:")
    msg.reverse()

    # create summary statistics text for this repo
    msg_summary = []
    if commits_info:
        msg_summary.append("\nGit Summary:")
        msg_summary.append(f"\n {'Repo:':<32} {url}")
        msg_summary.append(f"\n {'Total commits:':<32} {len(commits_info)}")
        # calendar days between first and last commit, less any requested offset
        timespan = (commits_info[-1]['date'].date() - commits_info[0]['date'].date()).days
        timespan = max(timespan - day_offset, 0)
        msg_summary.append(f"\n {'Timespan (days):':<32} {timespan:,} ({len(active_dates)} active)")
        mean_time = mean(total_times) if total_times else 0
        hours, mins = divmod(sum(total_times) + mean_time * missing_times, 60)
        msg_summary.append(f"\n {'Estimated work time (H:M):':<32} {int(hours)}:{int(mins):0>2}")
        n_lines_head = count_lines_in_head(repo)
        msg_summary.append(f"\n {'Total lines in HEAD:':<32} {n_lines_head}")
        insertions = [c['added'] for c in commits_info]
        msg_summary.append(f"\n {'Estimated unedited lines:':<32} {max(n_lines_head - (sum(insertions) - n_lines_head) - 1, 0)}")
        speeds = [c['lines_per_min'] for c in commits_info]
        msg_summary.append(f"\n {'Mean lines per minute:':<32} {mean(speeds):.2f} (std: {stdev(speeds) if len(speeds) > 1 else 0:.2f})")
        msg_summary.append(f"\n {'Max lines per minute:':<32} {max(speeds):.2f}")
        msg_summary.append(f"\n {'Mean insertions per commit:':<32} {mean(insertions):.2f} (std: {stdev(insertions) if len(insertions) > 1 else 0:.2f})")
        largest = max(commits_info, key=lambda c: c['added'] - c['deleted'])
        net = f"({largest['added'] - largest['deleted']})"
        msg_summary.append(f"\n {'Commit with most net insertions:':<32} {largest['date']} {largest['commit'][:7]} +{largest['added']} -{largest['deleted']} {net:<4}")

        # --- checks for scripted / AI-generated commit histories (all based on author dates) ---
        msg_summary.append("\n\nCommit Pattern Checks:")

        # gaps between commits within a session
        gaps = [c['gap_secs'] for c in commits_info if c['gap_secs'] is not None and 0 <= c['gap_secs'] < interval_mins * 60]
        if gaps:
            msg_summary.append(f"\n {'In-session gap (secs):':<32} min {min(gaps):.0f}, median {median(gaps):.0f}, mean {mean(gaps):.0f}")

        # commits made very soon after the previous one
        quick = sum(1 for c in commits_info if c['gap_secs'] is not None and 0 <= c['gap_secs'] < burst_secs)
        msg_summary.append(f"\n {f'Commits <{burst_secs}s after previous:':<32} {quick} ({quick / len(commits_info):.0%})")

        # longest unbroken run of quick commits
        burst = longest_burst(commits_info, burst_secs)
        if len(burst) > 1:
            span = (burst[-1]['date'] - burst[0]['date']).total_seconds()
            check = "  <-- CHECK" if len(burst) >= 5 else ""
            msg_summary.append(f"\n {f'Longest burst (<{burst_secs}s gaps):':<32} {len(burst)} commits in {span:.0f}s (+{sum(c['added'] for c in burst)} lines) from {burst[0]['date']}{check}")

            # how regular are the gaps in the burst? (only meaningful with enough gaps)
            burst_gaps = [c['gap_secs'] for c in burst[1:]]
            if len(burst_gaps) >= 5:
                gap_mean, gap_std = mean(burst_gaps), stdev(burst_gaps)
                cv = gap_std / gap_mean if gap_mean > 0 else 0
                check = "  <-- CHECK (script-like)" if cv < max_gap_cv else ""
                msg_summary.append(f"\n {'Burst gap regularity:':<32} {gap_mean:.1f}s ± {gap_std:.1f}s (CV {cv:.2f}){check}")
        else:
            msg_summary.append(f"\n {f'Longest burst (<{burst_secs}s gaps):':<32} none")

        # commit messages too long to have been typed in the time available
        fast_msgs = sum(1 for c in commits_info if c['msg_rate'] > max_msg_rate)
        check = "  <-- CHECK" if fast_msgs >= 3 else ""
        msg_summary.append(f"\n {f'Messages >{max_msg_rate} chars/s (M):':<32} {fast_msgs}{check}")

        # history rewritten (author and committer dates differ), grouped into the operations that did it
        events = rewrite_events(commits_info, rewrite_secs)
        n_rewritten = sum(len(e) for e in events)
        if events:
            msg_summary.append(f"\n {'Rewritten commits (R):':<32} {n_rewritten} in {len(events)} operation{'s' if len(events) > 1 else ''} (rebase / cherry-pick / amend)")
            for e in sorted(events, key=len, reverse=True)[:5]:
                first, last = min(c['date'] for c in e), max(c['date'] for c in e)
                authored = f"{first:%Y-%m-%d %H:%M:%S}" + (f" – {last:%H:%M:%S}" if last != first else "")
                msg_summary.append(f"\n   {e[0]['committed']:%Y-%m-%d %H:%M:%S}{'':<12}{len(e)} commit{'s' if len(e) > 1 else ''} replayed (authored {authored})")
            if len(events) > 5:
                msg_summary.append(f"\n   ...and {len(events) - 5} more")
        else:
            msg_summary.append(f"\n {'Rewritten commits (R):':<32} 0")

        msg_summary.append("\n Note: burst, gap and message checks use author dates, which rebase/cherry-pick do not change.\n")
    
    # return the text
    return "".join(msg_summary + msg)


def git_numstat(url, clone_path=None, interval_mins=120, day_offset=0):
    """
    * Gather summary statistics about a git repo by cloning into a local repo
    """
    # if local, just read it directly
    if exists(url):
        try:
            repo = Repo(url)
            return get_report(url, repo, interval_mins, day_offset=day_offset)
        except InvalidGitRepositoryError:
            print("ERROR: {url} is not a valid Git Repository.")
            exit()

    # otherwise, it is remote
    else:

        # if there is a clone path, make a copy of the repo there
        if clone_path:

            # get the path and make sure it exists
            path = Path(clone_path)
            path.mkdir(parents=True, exist_ok=True)

            # create a subdirectory name based on the repo name
            repo_name = basename(url.rstrip("/")).replace(".git", "")
            clone_dir = path / repo_name

            # clone the repo into the desired directory
            try:
                repo = Repo.clone_from(url, clone_dir, depth=None)
            except GitCommandError as e:

                # if the repo is already cloned, then do the report from that instead
                if "already exists and is not an empty directory" in e.stderr:
                    
                    # extract the destinatio path from the error message...
                    match = search(r"destination path '(.+?)'", e.stderr)
                    path = match.group(1) if match else None
                    
                    # ...then it to get a report on the local repo instead
                    if path:
                        print(f"Directory exists, producing report on existing directory ({path}).")
                        repo = Repo(path)
                        return get_report(url, repo, interval_mins, day_offset=day_offset)
                    
                    # if, for any reason we can't retrieve the path, exit
                    else:
                        print("Cannot retrieve path")
                        exit()

                # for other errors, just report and exit
                else:
                    print("Clone failed due to a git error:")
                    print(e.stderr)
                    exit()
            
            # get the summary text and return
            return get_report(url, repo, interval_mins, day_offset=day_offset)
            
        # if not, use a temp directory
        else:

            # prep a tmp directory just in case (can't get it to delete reliably without with statement)
            with TemporaryDirectory() as tmpdir:    # NB: all repo refs must be inside with statement
                print(f"created tmp directory: {tmpdir}")
                
                # clone the repo into the tmp directory
                try:
                    repo = Repo.clone_from(url, tmpdir, depth=None)
                except GitCommandError:
                    print(f"\nERROR: could not fetch remote {url} \nEither it doesn't exist, or you don't have permission.\n")
                    exit()
                
                # get the summary text and return
                return get_report(url, repo, interval_mins, day_offset=day_offset)
            

# run the script using the first argument as the URL
if __name__ == "__main__":
    from argparse import ArgumentParser
    parser = ArgumentParser(description="Summarise the commit history of a git repo.")
    parser.add_argument("url", nargs="?", default=None, help="local path or remote URL of the repo")
    parser.add_argument("output_dir", nargs="?", default=None, help="directory in which to clone the repo")
    parser.add_argument("--day-offset", type=int, default=0, help="number of days to subtract from the timespan")
    args = parser.parse_args()

    # if no url is passed, just use the repo for this tool
    url = args.url
    if url is None:
        print("\nNo URL provided - defaulting to https://github.com/jonnyhuck/gitsum")
        url = "https://github.com/jonnyhuck/gitsum"

    # launch the tool using the url (store in directory if required)
    msg = git_numstat(url, args.output_dir, day_offset=args.day_offset)

    # print the resulting message
    print(msg)
