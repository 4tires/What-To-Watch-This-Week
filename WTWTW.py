from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain
import re
import time
from typing import Optional

import pyperclip
from bs4 import BeautifulSoup
from json import load
from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from login_credentials import (
    username_credential,
    password_credential,
    chromedriver_path,
)

# -----------------------------------------------------------------------------
# SELENIUM INITIALIZATION AND LOGIN
# -----------------------------------------------------------------------------

URL = "https://www.flashscore.com/"

options = webdriver.FirefoxOptions()
options.add_argument("--ignore-certificate-errors")
options.add_argument("--ignore-ssl-errors")
options.set_capability("unhandledPromptBehavior", "dismiss")

service = Service(executable_path=chromedriver_path)
driver = webdriver.Firefox(service=service, options=options)
wait = WebDriverWait(driver, 15)

try:
    driver.get(URL)

    # The consent banner may not appear on every run.
    try:
        cookie_button = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.ID, "onetrust-accept-btn-handler"))
        )
        cookie_button.click()
    except TimeoutException:
        print("Cookie consent banner not displayed; continuing.")

    wait.until(EC.element_to_be_clickable((By.ID, "user-menu"))).click()
    wait.until(EC.element_to_be_clickable((By.CLASS_NAME, "email"))).click()
    wait.until(EC.presence_of_element_located((By.CLASS_NAME, "lsidDialog")))

    print("Login")

    username = wait.until(EC.visibility_of_element_located((By.ID, "email")))
    username.clear()
    username.send_keys(username_credential)

    password = wait.until(
        EC.visibility_of_element_located((By.NAME, "password"))
    )
    password.clear()
    password.send_keys(password_credential)

    login_button = wait.until(
        EC.element_to_be_clickable((By.CLASS_NAME, "wcl-button_eGaDi"))
    )
    login_button.click()

    # Confirm that the login dialog closes before starting the scrape.
    wait.until(
        EC.invisibility_of_element_located((By.CLASS_NAME, "lsidDialog"))
    )

except Exception:
    driver.quit()
    raise


# -----------------------------------------------------------------------------
# DATA MODEL AND CONFIGURATION
# -----------------------------------------------------------------------------

wtwtw_matches_scrape = []


@dataclass
class Match:
    time: str
    day: str
    match_id: str
    home: str
    away: str
    region: str
    competition: str
    round_name: Optional[str] = None
    home_sprite: Optional[str] = None
    away_sprite: Optional[str] = None
    competition_sprite: Optional[str] = None
    # First-leg result for two-legged ties (existing behaviour).
    home_score: Optional[str] = None
    away_score: Optional[str] = None
    # Score displayed for the current fixture on Flashscore, if available.
    current_home_score: Optional[str] = None
    current_away_score: Optional[str] = None
    bold: bool = False


# These round keywords trigger opening each relevant match page to fetch its round.
ROUND_KEYWORDS = [
    "qualification",
    "play offs",
    "play-offs",
    "relegation",
    "promotion",
    "copa",
    "cup",
]

round_translator = {
    "1/64-finals": "Round of 128",
    "1/32-finals": "Round of 64",
    "1/16-finals": "Round of 32",
    "1/8-finals": "Round of 16",
}


# -----------------------------------------------------------------------------
# SELENIUM FETCHING
# -----------------------------------------------------------------------------


def WTWTW():
    print("Fetching data from website")

    # Always close Firefox, including when scraping raises an exception.
    try:
        fetcher()
    finally:
        driver.quit()

    print("All scraping done")

    all_fixtures = list(chain.from_iterable(wtwtw_matches_scrape))
    parsed_matches = parser(all_fixtures)
    matches_with_comp_sprites = insert_competition_sprites(parsed_matches)
    matches_with_all_sprites = insert_teams_sprites(matches_with_comp_sprites)
    bolded_matches = bold_prompt(matches_with_all_sprites)

    print("Writing Reddit post.")
    post_text = post_writer(bolded_matches)
    pyperclip.copy(post_text)

    print("Completed.")
    print("Finished running WTWTW")


def get_page_state(browser):
    """Read the selected date and rendered match IDs in one browser call."""
    state = browser.execute_script("""
        const dateButton = document.querySelector(
            "button[data-testid='wcl-dayPickerButton']"
        );

        return {
            date: dateButton ? dateButton.getAttribute("aria-label") : null,
            matchIds: Array.from(
                document.querySelectorAll("div.event__match"),
                match => match.id || null
            )
        };
        """)

    if not state:
        return {"date": None, "match_ids": ()}

    return {
        "date": state.get("date"),
        "match_ids": tuple(
            match_id for match_id in (state.get("matchIds") or ()) if match_id
        ),
    }


def get_competition_groups(browser):
    """Return the currently rendered competition sections and their match IDs.

    Flashscore renders a competition header followed by its match rows as
    sibling elements. Reading the groups in JavaScript avoids Selenium element
    references becoming stale while the page updates.
    """
    return browser.execute_script("""
        const headers = Array.from(
            document.querySelectorAll("div.headerLeague__wrapper")
        );

        return headers.map((header, index) => {
            const titleWrapper = header.querySelector(
                "div.headerLeague__titleWrapper"
            );
            const competitionLink = titleWrapper
                ? titleWrapper.querySelector("a.headerLeague__title")
                : null;
            const regionElement = titleWrapper
                ? titleWrapper.querySelector(".headerLeague__category-text")
                : null;

            const matchIds = [];
            let sibling = header.nextElementSibling;

            while (
                sibling &&
                !sibling.matches("div.headerLeague__wrapper")
            ) {
                if (sibling.matches("div.event__match") && sibling.id) {
                    matchIds.push(sibling.id);
                }
                sibling = sibling.nextElementSibling;
            }

            return {
                index,
                competition: competitionLink
                    ? competitionLink.textContent.trim()
                    : null,
                region: regionElement
                    ? regionElement.textContent.trim()
                    : null,
                match_ids: matchIds
            };
        });
        """) or []


def competition_group_key(group):
    """Build a stable-enough identity for a competition section."""
    match_ids = group.get("match_ids") or []
    first_match_id = match_ids[0] if match_ids else f"index:{group['index']}"
    return (
        group.get("region") or "",
        group.get("competition") or "",
        first_match_id,
    )


def competition_groups_signature(groups):
    """Return a comparable snapshot of currently rendered competitions."""
    return tuple(
        (
            group.get("region"),
            group.get("competition"),
            tuple(group.get("match_ids") or ()),
        )
        for group in groups
    )


def scroll_competition_to_bottom(browser, competition_index):
    """Scroll to the last currently rendered match in one competition."""
    return browser.execute_script(
        """
        const headers = Array.from(
            document.querySelectorAll("div.headerLeague__wrapper")
        );
        const header = headers[arguments[0]];
        if (!header) return false;

        let sibling = header.nextElementSibling;
        let lastMatch = null;

        while (
            sibling &&
            !sibling.matches("div.headerLeague__wrapper")
        ) {
            if (sibling.matches("div.event__match")) {
                lastMatch = sibling;
            }
            sibling = sibling.nextElementSibling;
        }

        const target = lastMatch || header;
        target.scrollIntoView({block: "end", behavior: "instant"});
        return true;
        """,
        competition_index,
    )


def snapshot_competition(browser, competition_index):
    """Read one competition's current rows as plain HTML strings."""
    return browser.execute_script(
        """
        const headers = Array.from(
            document.querySelectorAll("div.headerLeague__wrapper")
        );
        const header = headers[arguments[0]];
        if (!header) return null;

        const titleWrapper = header.querySelector(
            "div.headerLeague__titleWrapper"
        );
        const competitionLink = titleWrapper
            ? titleWrapper.querySelector("a.headerLeague__title")
            : null;
        const regionElement = titleWrapper
            ? titleWrapper.querySelector(".headerLeague__category-text")
            : null;

        const rows = [];
        let sibling = header.nextElementSibling;

        while (
            sibling &&
            !sibling.matches("div.headerLeague__wrapper")
        ) {
            if (sibling.matches("div.event__match") && sibling.id) {
                rows.push({id: sibling.id, html: sibling.outerHTML});
            }
            sibling = sibling.nextElementSibling;
        }

        return {
            competition: competitionLink
                ? competitionLink.textContent.trim()
                : null,
            region: regionElement
                ? regionElement.textContent.trim()
                : null,
            rows
        };
        """,
        competition_index,
    )


def get_selected_date_label():
    date_label = get_page_state(driver)["date"]

    if not date_label:
        raise RuntimeError(
            "Flashscore's selected date button has no aria-label."
        )

    return date_label


def fetcher():
    days = 7

    for day_index in range(days):
        checked_matches = get_favourite_matches()
        wtwtw_matches_scrape.append(checked_matches)
        print(
            f"Completed day {day_index + 1}/{days}: "
            f"captured {len(checked_matches)} favourited matches."
        )

        if day_index == days - 1:
            print("Completed all days")
            return

        previous_state = get_page_state(driver)
        previous_date = previous_state["date"]
        previous_match_ids = previous_state["match_ids"]

        if not previous_date:
            raise RuntimeError(
                "Could not read Flashscore's selected date before navigating."
            )

        # Return the page and any nested scrollable lists to the top so the
        # date-picker control is accessible after scanning the whole fixture list.
        driver.execute_script("""
            window.scrollTo(0, 0);
            const elements = [document.scrollingElement,
                              ...document.querySelectorAll("*")];
            for (const element of elements) {
                if (element && element.scrollTop) element.scrollTop = 0;
            }
            """)

        next_button = wait.until(
            EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "button[data-day-picker-arrow='next']")
            )
        )
        next_button.click()

        # Wait for both the selected date and the displayed match rows to update.
        def page_updated(browser):
            current_state = get_page_state(browser)
            return (
                current_state["date"]
                and current_state["date"] != previous_date
                and current_state["match_ids"] != previous_match_ids
            )

        wait.until(page_updated)


def needs_round_fetch(competition_name: str) -> bool:
    name_lower = competition_name.lower()
    return any(keyword in name_lower for keyword in ROUND_KEYWORDS)


def fetch_competition_with_round(match_div, main_window):
    link_el = match_div.find("a", class_="eventRowLink")
    if link_el is None or not link_el.get("href"):
        raise RuntimeError(
            f"No detail link found for match {match_div.get('id')}"
        )

    detail_url = link_el["href"]
    existing_handles = set(driver.window_handles)

    try:
        driver.execute_script("window.open(arguments[0]);", detail_url)

        WebDriverWait(driver, 15).until(
            lambda browser: len(browser.window_handles) > len(existing_handles)
        )

        new_handles = set(driver.window_handles) - existing_handles
        if not new_handles:
            raise RuntimeError(
                f"Could not open a detail tab for match {match_div.get('id')}"
            )

        detail_handle = next(iter(new_handles))
        driver.switch_to.window(detail_handle)

        WebDriverWait(driver, 15).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, '[data-testid="wcl-breadcrumbsItem"]')
            )
        )

        detail_soup = BeautifulSoup(driver.page_source, "html.parser")
        breadcrumb_items = detail_soup.select(
            'li[data-testid="wcl-breadcrumbsItem"] span[itemprop="name"]'
        )

        if not breadcrumb_items:
            raise RuntimeError(
                f"No breadcrumb found on match detail page: {detail_url}"
            )

        return breadcrumb_items[-1].get_text(strip=True)

    finally:
        # Close any tab opened by this function and always return to the main tab.
        for handle in set(driver.window_handles) - existing_handles:
            driver.switch_to.window(handle)
            driver.close()

        if main_window in driver.window_handles:
            driver.switch_to.window(main_window)


def get_favourite_matches():
    """Collect favourited matches by scrolling competition sections.

    Instead of bringing every individual fixture into view, this walks through
    each competition section, scrolls to the end of that section, and snapshots
    its match rows in one browser-side operation. If scrolling causes another
    competition or more match rows to load, the new content is processed too.
    """
    wait.until(
        EC.presence_of_element_located(
            (By.CSS_SELECTOR, "div.headerLeague__wrapper")
        )
    )
    date = get_selected_date_label()
    main_window = driver.current_window_handle

    favourite_matches_by_id = {}
    scanned_match_ids = set()
    visited_competitions = set()
    competition_scan_failures = {}
    consecutive_stable_passes = 0
    maximum_iterations = 300
    maximum_row_batches_per_competition = 20

    for _ in range(maximum_iterations):
        groups = get_competition_groups(driver)
        if not groups:
            raise RuntimeError(
                f"No competition sections were found while scanning {date}."
            )

        # Process the next competition that has not been visited, or that now
        # contains match rows that were loaded after an earlier visit.
        pending_group = None
        for group in groups:
            group_key = competition_group_key(group)
            has_unscanned_matches = any(
                match_id not in scanned_match_ids
                for match_id in (group.get("match_ids") or ())
            )
            if group_key not in visited_competitions or has_unscanned_matches:
                pending_group = group
                break

        if pending_group is not None:
            competition_index = pending_group["index"]
            expected_competition = pending_group.get("competition")
            expected_region = pending_group.get("region")
            previous_ids = set(pending_group.get("match_ids") or ())
            collected_rows = {}
            snapshot = None

            try:
                # Capture before scrolling as well as after it. This protects
                # against pages that virtualize earlier rows while scrolling.
                first_snapshot = snapshot_competition(
                    driver, competition_index
                )
                if first_snapshot:
                    for row in first_snapshot.get("rows", ()):
                        if row.get("id"):
                            collected_rows[row["id"]] = row["html"]

                for _ in range(maximum_row_batches_per_competition):
                    if not scroll_competition_to_bottom(
                        driver, competition_index
                    ):
                        break

                    # Give Flashscore a brief opportunity to append rows for
                    # this competition before taking the next DOM snapshot.
                    time.sleep(0.15)
                    snapshot = snapshot_competition(driver, competition_index)
                    if not snapshot:
                        break

                    current_ids = set()
                    for row in snapshot.get("rows", ()):
                        row_id = row.get("id")
                        if row_id:
                            current_ids.add(row_id)
                            collected_rows[row_id] = row["html"]

                    newly_loaded_ids = current_ids - previous_ids
                    previous_ids.update(current_ids)
                    if not newly_loaded_ids:
                        break

            except (StaleElementReferenceException, NoSuchElementException):
                # The JavaScript snapshots do not retain WebElements, but a
                # page navigation/re-render can still interrupt a browser call.
                snapshot = None

            if snapshot is None:
                failure_key = competition_group_key(pending_group)
                competition_scan_failures[failure_key] = (
                    competition_scan_failures.get(failure_key, 0) + 1
                )
                if competition_scan_failures[failure_key] >= 3:
                    raise RuntimeError(
                        "Could not inspect competition "
                        f"'{expected_competition}' ({expected_region}) on {date} "
                        "after 3 attempts."
                    )
                continue

            competition_name = (
                snapshot.get("competition") or expected_competition
            )
            region_name = snapshot.get("region") or expected_region
            if not competition_name or not region_name:
                raise RuntimeError(
                    "Could not identify the competition and region for a section "
                    f"on {date} (section index {competition_index})."
                )

            # Mark both the original and refreshed section identities. The
            # first match can appear only after scrolling on lazy-loaded pages.
            visited_competitions.add(competition_group_key(pending_group))
            visited_competitions.add(
                competition_group_key(
                    {
                        "index": competition_index,
                        "competition": competition_name,
                        "region": region_name,
                        "match_ids": list(collected_rows),
                    }
                )
            )

            for match_id, row_html in collected_rows.items():
                if match_id in scanned_match_ids:
                    continue
                scanned_match_ids.add(match_id)

                match_soup = BeautifulSoup(row_html, "html.parser")
                match_div = match_soup.find("div", class_="event__match")
                if match_div is None:
                    print(
                        f"Warning: match row {match_id} disappeared during capture."
                    )
                    continue

                favourite_button = match_div.find(
                    "button", attrs={"data-testid": "wcl-favorite-active"}
                )
                if favourite_button is None:
                    continue

                match_div["data-competition-name"] = competition_name
                match_div["data-region-name"] = region_name
                match_div["data-date-day"] = date
                favourite_matches_by_id[match_id] = match_div

            consecutive_stable_passes = 0
            continue

        # All currently known competitions have been visited. Move to the end
        # of the last competition to trigger loading of further sections.
        before_signature = competition_groups_signature(groups)
        last_group = groups[-1]
        scroll_competition_to_bottom(driver, last_group["index"])

        try:
            WebDriverWait(driver, 3).until(
                lambda browser: competition_groups_signature(
                    get_competition_groups(browser)
                )
                != before_signature
            )
            consecutive_stable_passes = 0
        except TimeoutException:
            consecutive_stable_passes += 1
            if consecutive_stable_passes >= 3:
                break

    else:
        print(
            f"Warning: reached the {maximum_iterations}-iteration scan limit on {date}."
        )

    print(
        f"Scanned {len(visited_competitions)} competition sections and "
        f"{len(scanned_match_ids)} match rows on {date}; "
        f"found {len(favourite_matches_by_id)} favourited matches."
    )

    # Fetch round names only after collecting all competition sections, so
    # opening detail tabs cannot interrupt the main-page scan.
    for match_div in favourite_matches_by_id.values():
        competition_name = match_div["data-competition-name"]
        if needs_round_fetch(competition_name):
            match_div["data-competition-name"] = fetch_competition_with_round(
                match_div, main_window
            )

    return list(favourite_matches_by_id.values())


# -----------------------------------------------------------------------------
# TRANSFORMATION LOGIC
# -----------------------------------------------------------------------------


def parser(checked_matches):
    """Transform raw starred-match BeautifulSoup tags into Match objects."""

    parsed_matches = []

    for fixture in checked_matches:
        # Match time. Some rows do not expose a time (for example, certain
        # completed or otherwise unusual fixtures), so handle that explicitly.
        time_element = fixture.find(
            "span", attrs={"data-testid": "wcl-stageTime"}
        )
        if time_element is None:
            match_time = "No time"
        else:
            match_time = (
                time_element.get_text(strip=True)
                .replace(":", "")
                .replace("FRO", "")
                .strip()
            )
            if not match_time:
                match_time = "No time"

        # Flashscore currently exposes two variants of the participant markup.
        home_element = fixture.select_one(
            ".event__homeParticipant, .event__participant--home"
        )
        away_element = fixture.select_one(
            ".event__awayParticipant, .event__participant--away"
        )

        if home_element is None or away_element is None:
            raise RuntimeError(
                f"Could not identify both teams in match {fixture.get('id')}"
            )

        home_team = home_element.get_text(strip=True)
        away_team = away_element.get_text(strip=True)

        # Remove countries in brackets in international competitions.
        if " (" in home_team:
            home_team = home_team[: home_team.find(" (")]
        if " (" in away_team:
            away_team = away_team[: away_team.find(" (")]

        # Check whether Flashscore provides a first-leg result.
        # The info icon's test ID can change, so identify it by its stable
        # info-icon class/data-icon. This script uses the English Flashscore page.
        # Keep the existing home/away score orientation unchanged.
        home_score = None
        away_score = None

        info_icon = fixture.select_one(
            ".event__icon--info[aria-label], "
            "[data-icon='settings_info-rounded'][aria-label]"
        )

        if info_icon is not None:
            aria_label = info_icon.get("aria-label", "")
            first_leg = re.search(
                r"First leg result:\s*(\d+)\s*[-–]\s*(\d+)",
                aria_label,
                flags=re.IGNORECASE,
            )
            if first_leg is not None:
                home_score, away_score = first_leg.group(1), first_leg.group(2)

        # Read the score of the current fixture separately from the first-leg
        # result. Scheduled matches usually contain '-' in these elements.
        def read_current_score(selector):
            score_element = fixture.select_one(selector)
            if score_element is None:
                return None

            score = score_element.get_text(strip=True)
            if score in {"", "-", "–", "—"}:
                return None
            return score

        current_home_score = read_current_score(".event__score--home")
        current_away_score = read_current_score(".event__score--away")

        # Separate competition from round without splitting hyphenated
        # competition names such as "A-League".
        comp_string = fixture.get("data-competition-name")
        if not comp_string:
            raise RuntimeError(
                f"Missing competition name for match {fixture.get('id')}"
            )

        if " - " in comp_string:
            competition, round_name = comp_string.split(" - ", 1)
            competition = competition.strip()
            round_name = round_name.strip()
        else:
            competition = comp_string.strip()
            round_name = None

        if round_name is not None and "Play Offs - " in round_name:
            round_name = round_name.split("-", 1)[-1].strip()

        if round_name is not None and "1/" in round_name:
            round_name = round_translator.get(round_name, round_name)

        match_date = fixture.get("data-date-day")
        region_name = fixture.get("data-region-name")
        if not match_date or not region_name:
            raise RuntimeError(
                f"Missing date or region metadata for match {fixture.get('id')}"
            )

        parsed_matches.append(
            Match(
                time=match_time,
                day=match_date,
                match_id=fixture["id"],
                home=home_team,
                away=away_team,
                region=region_name.title(),
                competition=competition,
                round_name=round_name,
                home_score=home_score,
                away_score=away_score,
                current_home_score=current_home_score,
                current_away_score=current_away_score,
            )
        )

    return parsed_matches


# -----------------------------------------------------------------------------
# SPRITE LOGIC
# -----------------------------------------------------------------------------


def insert_competition_sprites(parsed_matches):
    with open(
        "./TeamNames-Sprites/CompNames-Sprites.json", "r", encoding="utf8"
    ) as file:
        competition_sprite_json = load(file)

    for fixture in parsed_matches:
        region_data = competition_sprite_json.get(fixture.region)
        if region_data is None:
            print(
                f"No region entry for '{fixture.region}' "
                f"(fixture {fixture.match_id})"
            )
            continue

        competition_entry = region_data.get(fixture.competition)
        if competition_entry is None:
            print(
                f"No competition entry for '{fixture.competition}' "
                f"in region '{fixture.region}' (fixture {fixture.match_id})"
            )
            continue

        sprite = competition_entry.get("Sprite")
        if sprite is None:
            print(
                f"No sprite found for '{fixture.competition}' "
                f"(fixture {fixture.match_id})"
            )
            continue

        fixture.competition = competition_entry.get(
            "Proper", fixture.competition
        )
        fixture.competition_sprite = sprite

    return parsed_matches


def insert_teams_sprites(parsed_matches):
    with open(
        "./TeamNames-Sprites/TeamNames-Sprites.json", "r", encoding="utf8"
    ) as file:
        team_sprite_json = load(file)

    for fixture in parsed_matches:
        for side in ("home", "away"):
            team_name = getattr(fixture, side)
            entry = team_sprite_json.get(team_name)

            if entry is None:
                print(
                    f"No team entry for '{team_name}' "
                    f"(fixture {fixture.match_id})"
                )
                continue

            proper_name = entry.get("Proper")
            if proper_name is not None:
                setattr(fixture, side, proper_name)

            sprite = entry.get("Sprite")
            if sprite is None:
                print(
                    f"No sprite found for '{team_name}' "
                    f"(fixture {fixture.match_id})"
                )
                continue

            setattr(fixture, f"{side}_sprite", sprite)

    return parsed_matches


# -----------------------------------------------------------------------------
# REDDIT POST LOGIC
# -----------------------------------------------------------------------------


def group_fixtures_by_day(parsed_matches):
    fixtures_by_day = {}

    for fixture in parsed_matches:
        day_of_week = fixture.day.split(",")[0]
        fixtures_by_day.setdefault(day_of_week, []).append(fixture)

    return fixtures_by_day


def bold_prompt(parsed_matches):
    fixtures_by_day = group_fixtures_by_day(parsed_matches)
    no_list = {"n", "no", "none"}

    for day, fixtures in fixtures_by_day.items():
        print(f"\n--- {day} ---")

        for index, fixture in enumerate(fixtures):
            score_details = []
            if (
                fixture.current_home_score is not None
                and fixture.current_away_score is not None
            ):
                score_details.append(
                    f"Score: {fixture.current_home_score}-"
                    f"{fixture.current_away_score}"
                )
            if (
                fixture.home_score is not None
                and fixture.away_score is not None
            ):
                score_details.append(
                    f"1st leg: {fixture.home_score}-{fixture.away_score}"
                )

            score_str = (
                f" ({'; '.join(score_details)})" if score_details else ""
            )

            print(
                f"{index} : {fixture.home} vs {fixture.away}"
                f"{score_str} in {fixture.competition}"
            )

        while True:
            print(
                "Select which fixtures to bold. Separate numbers with a space. "
                'For example: "1 2 3 4". Or enter [n, no, none] '
                "to bold none of the fixtures."
            )
            response = input("Make selection: ").strip()

            if response.lower() in no_list:
                break

            selected = response.split()
            if selected and all(
                item.isdigit() and int(item) < len(fixtures)
                for item in selected
            ):
                break

            print("\nInvalid input in fixture selection.")

        if response.lower() not in no_list:
            for index in response.split():
                fixtures[int(index)].bold = True

    return parsed_matches


def post_writer(parsed_matches):
    intro = (
        "These posts are as much for me as they are for you. So please feel free to reply "
        "with your suggestions for what to watch, and make a case for any game to be "
        "considered 'must watch', in which case I will bold it. The time zone used to sort "
        "games was LIS (Lisbon) time zone, so no, the game is not on a wrong date.\n\n---\n\n"
    )

    table_header = (
        "| Time (LIS / LIS -5) | Match | Competition | Round |\n"
        "|---|---|---|---|\n"
    )

    fixtures_by_day = group_fixtures_by_day(parsed_matches)
    lines = [intro]

    for day, fixtures in fixtures_by_day.items():
        lines.append(f"\n***{day}***\n\n")
        lines.append(table_header)

        for fixture in sorted(fixtures, key=lambda match: match.time):
            if len(fixture.time) == 4 and fixture.time.isdigit():
                timestamp = datetime.strptime(fixture.time, "%H%M")
                timestamp_minus_5 = timestamp - timedelta(hours=5)
                timestamp_str = (
                    timestamp.strftime("%H:%M")
                    + " / "
                    + timestamp_minus_5.strftime("%H:%M")
                )
            else:
                timestamp_str = fixture.time

            fixture_separator = " vs "
            if (
                fixture.home_score is not None
                or fixture.away_score is not None
            ):
                fixture_separator = (
                    f" ({fixture.home_score}){fixture_separator}"
                    f"({fixture.away_score}) "
                )

            home_part = (
                f"{fixture.home_sprite} {fixture.home}"
                if fixture.home_sprite
                else fixture.home
            )
            away_part = (
                f"{fixture.away} {fixture.away_sprite}"
                if fixture.away_sprite
                else fixture.away
            )
            fixture_cell = home_part + fixture_separator + away_part

            # Append the current fixture score without changing the existing
            # first-leg score presentation or orientation.
            if (
                fixture.current_home_score is not None
                and fixture.current_away_score is not None
            ):
                fixture_cell += (
                    f" [score: {fixture.current_home_score}-"
                    f"{fixture.current_away_score}]"
                )

            competition_cell = (
                f"{fixture.competition_sprite} {fixture.competition}"
                if fixture.competition_sprite
                else fixture.competition
            )
            round_cell = fixture.round_name if fixture.round_name else ""

            cells = [
                timestamp_str,
                fixture_cell,
                competition_cell,
                round_cell,
            ]

            if fixture.bold:
                row = (
                    "| "
                    + " | ".join(
                        f"**{cell}**" if cell else "" for cell in cells
                    )
                    + " |"
                )
            else:
                row = "| " + " | ".join(cells) + " |"

            lines.append(row + "\n")

    lines.append("\nr/WhatToWatchThisWeek")
    return "".join(lines)


if __name__ == "__main__":
    try:
        input("Press Enter to Continue...")
        WTWTW()
    except Exception:
        # WTWTW closes the driver after scraping. This also covers failures
        # before WTWTW starts, while avoiding errors if Firefox is already closed.
        try:
            driver.quit()
        except Exception:
            pass
        raise
