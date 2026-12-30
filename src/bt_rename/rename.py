import pprint
import sys
from dotenv import load_dotenv
import os
from typing import List, Optional, Dict, Any, Tuple
import requests
import json
from importlib import resources
import argparse

import anitopy

TMDB_API_KEY = os.getenv("TMDB_API_KEY")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "google/gemini-3.1-flash-lite-preview")


def query_tmdb(title: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    assert TMDB_API_KEY, "TMDB_API_KEY is not set"

    try:
        tv_search_url = f"https://api.themoviedb.org/3/search/tv"
        params: Dict[str, str] = {
            "api_key": TMDB_API_KEY,
            "query": title,
            "language": "zh-CN"
        }

        response = requests.get(tv_search_url, params=params, timeout=10)
        response.raise_for_status()
        results = response.json().get("results")

        if results:
            best_match = results[0]
            tv_id = best_match["id"]

            details_url = f"https://api.themoviedb.org/3/tv/{tv_id}"
            details_response = requests.get(
                details_url, params={"api_key": TMDB_API_KEY, "language": "zh-CN"}, timeout=10)
            details_response.raise_for_status()

            return "TV", details_response.json()

        movie_search_url = f"https://api.themoviedb.org/3/search/movie"
        response = requests.get(movie_search_url, params=params, timeout=10)
        response.raise_for_status()
        results = response.json().get("results")

        if results:
            best_match = results[0]
            movie_id = best_match["id"]

            details_url = f"https://api.themoviedb.org/3/movie/{movie_id}"
            details_response = requests.get(
                details_url, params={"api_key": TMDB_API_KEY, "language": "zh-CN"}, timeout=10)
            details_response.raise_for_status()

            return "MOVIE", details_response.json()

        return None

    except requests.exceptions.RequestException as e:
        print(f"Error querying TMDB: {e}", file=sys.stderr)
        return None


def extract_anime_name(dir_name: str) -> str:
    parsed: Optional[Dict[str, Any]] = anitopy.parse(dir_name)  # type: ignore
    if parsed is None:
        return dir_name

    return parsed.get("anime_title", dir_name)


def simplify_tmdb_result(media_type: str, result: Dict[str, Any]) -> Dict[str, Any]:
    match media_type:
        case "TV":
            return {
                "name": result.get("name"),
                "first_air_date": result.get("first_air_date"),
                "seasons": [
                    {
                        "episode_count": season.get("episode_count"),
                        "name": season.get("name"),
                        "season_number": season.get("season_number")
                    }
                    for season in result.get("seasons", [])
                ] if "seasons" in result else []
            }
        case "MOVIE":
            return {
                "title": result.get("title"),
                "release_date": result.get("release_date"),
            }
        case _:
            raise ValueError(f"Unsupported media type: {media_type}")


def normalize_rename_response(paths: List[str], rename_response: str) -> Optional[Dict[str, str]]:
    if not rename_response or not rename_response.strip():
        print("Empty rename response received.", file=sys.stderr)
        return None

    if rename_response.startswith("```json") and rename_response.endswith("```"):
        rename_response = rename_response[len("```json"): -len("```")].strip()

    try:
        response_json = json.loads(rename_response)
    except json.JSONDecodeError as e:
        print(f"Failed to parse JSON response: {e}", file=sys.stderr)
        print(f"Raw response: {rename_response}", file=sys.stderr)
        return None

    if 'result' not in response_json:
        print("No 'result' field in rename response JSON.", file=sys.stderr)
        return None

    result: List[str] = response_json['result']

    if len(result) != len(paths):
        print("Mismatch between number of paths and rename results.", file=sys.stderr)
        print(f"Paths: {paths}", file=sys.stderr)
        print(f"Results: {result}", file=sys.stderr)
        return None

    return {original: new for original, new in zip(paths, result)}


def generate_rename_response(paths: List[str], tmdb_info: Optional[Dict[str, Any]], prompt: str) -> Optional[str]:
    assert OPENROUTER_API_KEY, "OPENROUTER_API_KEY is not set"
    assert OPENROUTER_MODEL, "OPENROUTER_MODEL is not set"

    full_prompt = prompt.replace("<<FILES>>", '\n'.join(paths))

    if tmdb_info:
        full_prompt = full_prompt.replace("<<TMDB_INFO>>", str(tmdb_info))

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json"
    }
    data: Dict[str, Any] = {
        "model": OPENROUTER_MODEL,
        "messages": [{"role": "user", "content": full_prompt}],
        "temperature": 0.2
    }

    try:
        response = requests.post("https://openrouter.ai/api/v1/chat/completions",
                                 headers=headers, json=data, timeout=30)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"].strip()
    except requests.exceptions.RequestException as e:
        print(f"Error querying OpenRouter: {e}, headers: {headers}, data: {data}", file=sys.stderr)
        return None


def diff_rename_files(rename_map: Dict[str, str]) -> None:
    print("Diff:")
    for original, new in rename_map.items():
        print(f"'{original}'\t -> '{new}'")


def filter_hidden_paths(paths: List[str]) -> List[str]:
    filtered_paths: List[str] = []
    for path in paths:
        if not path.strip():
            continue

        path_parts = path.split(os.sep)
        has_hidden = any(part.startswith('.') and part not in ['.', '..'] for part in path_parts)
        if not has_hidden:
            filtered_paths.append(path)
    return filtered_paths


def has_subtitle_files(paths: List[str]) -> bool:
    # FIXME: different folders will be ignored
    subtitle_extensions = {'.srt', '.ass', '.ssa', '.vtt', '.sub', '.idx', '.sup'}

    for path in paths:
        _, ext = os.path.splitext(path.lower())
        if ext in subtitle_extensions:
            return True

    return False


def has_video_files(paths: List[str]) -> bool:
    video_extensions = {'.mp4', '.mkv', '.avi', '.mov', '.wmv'}

    for path in paths:
        _, ext = os.path.splitext(path.lower())
        if ext in video_extensions:
            return True

    return False


def common_parent_directory(paths: List[str]) -> str:
    if not paths:
        return ''

    dirs = [os.path.dirname(path) for path in paths]
    common_path = os.path.commonpath(dirs)

    path_parts = common_path.split(os.sep)
    if len(path_parts) > 1:
        return path_parts[-1]

    return common_path


def execute_rename_plan(rename_map: Dict[str, str]) -> None:
    for original, new in rename_map.items():
        new_dir = os.path.dirname(new)
        if new_dir and not os.path.exists(new_dir):
            os.makedirs(new_dir)

        os.rename(original, new)
        print(f"Renamed '{original}' to '{new}'", file=sys.stderr)


def generate_rename_plan(terms: str, paths: List[str]) -> Optional[Dict[str, str]]:
    try:
        prompt_resource = resources.files('bt_rename').joinpath('rename_plan_prompt.txt')
        prompt = prompt_resource.read_text()
    except Exception as e:
        print(f"Error loading prompt file: {e}")
        return None

    tmdb_info: Optional[Dict[str, Any]] = None
    if tmdb_result := query_tmdb(terms):
        tmdb_info = simplify_tmdb_result(*tmdb_result)
        print("TMDB info: ", file=sys.stderr)
        pprint.pprint(tmdb_info, stream=sys.stderr, indent=2)
    else:
        print("No TMDB info found by terms: ", terms, file=sys.stderr)

    rename_response = generate_rename_response(paths, tmdb_info, prompt)
    if not rename_response:
        print("Failed to generate rename response.", file=sys.stderr)
        return None

    return normalize_rename_response(paths, rename_response)


def fetch_paths_recursively(directory: str, max_depth: int = 2) -> List[str]:
    try:
        entries: List[str] = []
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.startswith('.') and entry.name not in ['.', '..']:
                    continue

                entries.append(entry.path)
    except PermissionError as e:
        print(f"Permission denied: {e}", file=sys.stderr)
        return []

    entries.sort()

    if has_video_files(entries):
        return entries
    else:
        if max_depth <= 1:
            return entries
        else:
            all_entries: List[str] = []
            for entry in entries:
                if os.path.isdir(entry):
                    all_entries.extend(fetch_paths_recursively(entry, max_depth - 1))
            return all_entries


def main():
    parser = argparse.ArgumentParser(description="BT rename utility")
    parser.add_argument("--terms", "-t", type=str, default="", help="Terms to search for in TMDB")
    parser.add_argument("--dry-run", "-d", default=False, action="store_true",
                        help="Perform a dry run without making actual changes")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    parser.add_argument("--no-subtitles", "-n", default=False,
                        action="store_true", help="Do not require subtitle files")
    parser.add_argument("--max-depth", type=int, default=2, help="Maximum directory traversal depth")
    parser.add_argument("directories", type=str, nargs="*", default=None, help="Target directories")
    args = parser.parse_args()

    load_dotenv()

    if not args.directories:
        path_str = sys.stdin.read()
        paths = filter_hidden_paths(path_str.strip().split('\n'))
    else:
        paths: List[str] = []
        for dir in args.directories:
            if os.path.isdir(dir):
                paths.extend(fetch_paths_recursively(dir, max_depth=args.max_depth))

    if not paths:
        print("No valid paths provided.", file=sys.stderr)
        sys.exit(1)

    if not args.no_subtitles and not args.dry_run:
        if not has_subtitle_files(paths):
            print("No subtitle files found. Skipping rename process.", file=sys.stderr)
            print("Use --no-subtitles to disable this check.", file=sys.stderr)
            sys.exit(1)

    common_dir = common_parent_directory(paths)
    if not args.terms:
        # e.g.
        # /path/to/anime/season1/S01E01.mkv
        # /path/to/anime/season2/S02E01.mkv
        anime_name = extract_anime_name(common_dir)
    else:
        anime_name = args.terms

    rename_plan = generate_rename_plan(anime_name, paths)
    if not rename_plan:
        print("Failed to generate rename plan.", file=sys.stderr)
        sys.exit(1)

    if args.debug:
        print("Paths to be renamed:", file=sys.stderr)
        for p in paths:
            print(f"  {p}", file=sys.stderr)

        print("Rename plan:", file=sys.stderr)
        pprint.pprint(rename_plan, stream=sys.stderr, indent=2)

    diff_rename_files(rename_plan)
    if args.directories:
        while True:
            try:
                confirm = input("Proceed with the renaming? (y/N): ").strip().lower()

                if confirm == 'y':
                    break
                elif confirm == 'n' or confirm == '':
                    print("\nAborting rename operation.", file=sys.stderr)
                    sys.exit(0)
                else:
                    print("Invalid input. Please enter 'y' or 'n'.")

            except KeyboardInterrupt:
                print("\n\nOperation cancelled by user. Exiting...", file=sys.stderr)
                sys.exit(1)

    output_name = f".{anime_name}.rename-plan.json" if anime_name else ".rename-plan.json"
    with open(os.path.join(os.getcwd(), output_name), "w") as f:
        json.dump(rename_plan, f, indent=2, ensure_ascii=False)

    if not args.dry_run:
        execute_rename_plan(rename_plan)

        if os.path.isdir(common_dir) and not os.listdir(common_dir):
            os.rmdir(common_dir)
            print(f"Removed empty directory: {common_dir}", file=sys.stderr)


if __name__ == "__main__":
    main()
