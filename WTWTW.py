from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain
import re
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
from selenium.webdriver.common.action_chains import ActionChains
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
    home_score: Optional[str] = None
    away_score: Optional[str] = None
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


def get_event_match_ids(browser):
    """Return IDs for match rows currently rendered by Flashscore."""
    return browser.execute_script("""
        return Array.from(
            document.querySelectorAll("div.event__match"),
            match => match.id || null
        ).filter(Boolean);
        """) or []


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


def get_competition_and_region_for_match(match_div):
    wrapper = match_div.find_previous(
        "div", class_="headerLeague__titleWrapper"
    )
    if wrapper is None:
        raise RuntimeError(
            f"No competition header found for match {match_div.get('id')}"
        )

    header = wrapper.find("a", class_="headerLeague__title")
    region = wrapper.find("span", class_="headerLeague__category-text")

    if header is None or region is None:
        raise RuntimeError(
            f"Incomplete competition header for match {match_div.get('id')}"
        )

    return header.get_text(strip=True), region.get_text(strip=True)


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


def capture_match_row(match_id):
    """Scroll to and snapshot one row after triggering its hover state.

    The returned data contains plain strings, not Selenium WebElements, so a
    later Flashscore DOM refresh cannot invalidate the captured match.
    """
    for attempt in range(3):
        try:
            row_exists = driver.execute_script(
                """
                const row = document.getElementById(arguments[0]);
                if (!row) return false;
                row.scrollIntoView({block: "center"});
                return true;
                """,
                match_id,
            )
            if not row_exists:
                continue

            row_element = driver.find_element(By.ID, match_id)
            ActionChains(driver).move_to_element(row_element).pause(
                0.12
            ).perform()

            return driver.execute_script(
                """
                const row = document.getElementById(arguments[0]);
                if (!row) return null;

                const favouriteButton = row.querySelector(
                    "button[data-testid='wcl-favorite-active']"
                );

                // Find the latest league header that precedes this match row.
                let precedingHeader = null;
                const headers = document.querySelectorAll(
                    "div.headerLeague__titleWrapper"
                );
                for (const header of headers) {
                    const relation = header.compareDocumentPosition(row);
                    if (relation & Node.DOCUMENT_POSITION_FOLLOWING) {
                        precedingHeader = header;
                    } else {
                        break;
                    }
                }

                const competitionLink = precedingHeader
                    ? precedingHeader.querySelector("a.headerLeague__title")
                    : null;
                const regionElement = precedingHeader
                    ? precedingHeader.querySelector(".headerLeague__category-text")
                    : null;

                return {
                    html: row.outerHTML,
                    isFavourite: Boolean(favouriteButton),
                    competition: competitionLink
                        ? competitionLink.textContent.trim()
                        : null,
                    region: regionElement
                        ? regionElement.textContent.trim()
                        : null
                };
                """,
                match_id,
            )

        except (StaleElementReferenceException, NoSuchElementException):
            # Flashscore can replace a row while it is being brought into view.
            # Reacquire it by ID and try again rather than keeping stale handles.
            continue

    return None


def scroll_past_last_match(match_id):
    """Move the relevant list beyond its last rendered row to trigger loading."""
    driver.execute_script(
        """
        const lastRow = document.getElementById(arguments[0]);
        if (!lastRow) return;

        lastRow.scrollIntoView({block: "end"});

        // Prefer the nearest scrollable ancestor containing the fixture list.
        let scroller = lastRow.parentElement;
        while (scroller && scroller !== document.body &&
               scroller !== document.documentElement) {
            const style = window.getComputedStyle(scroller);
            const canScroll = scroller.scrollHeight > scroller.clientHeight + 20;
            const scrollableOverflow =
                style.overflowY === "auto" || style.overflowY === "scroll";
            if (canScroll && scrollableOverflow) break;
            scroller = scroller.parentElement;
        }

        if (!scroller || scroller === document.body ||
            scroller === document.documentElement) {
            scroller = document.scrollingElement;
        }

        if (scroller) {
            const step = Math.max(450, (scroller.clientHeight || window.innerHeight) * 0.75);
            scroller.scrollTop = Math.min(
                scroller.scrollTop + step,
                scroller.scrollHeight
            );
        }
        """,
        match_id,
    )


def get_favourite_matches():
    """Collect all favourited match rows, including rows loaded while scrolling.

    Flashscore may lazy-load match rows and only expose their favourite controls
    when a row is brought into view. This scans the currently rendered rows,
    scrolls through the list to trigger further loading, and accumulates unique
    favourited rows by match ID.
    """
    wait.until(EC.presence_of_element_located((By.CLASS_NAME, "event__match")))
    date = get_selected_date_label()
    main_window = driver.current_window_handle

    favourite_matches_by_id = {}
    scanned_match_ids = set()
    capture_failures = {}
    consecutive_empty_passes = 0
    maximum_passes = 100

    for _ in range(maximum_passes):
        current_match_ids = get_event_match_ids(driver)
        if not current_match_ids:
            raise RuntimeError(
                f"No match rows were found while scanning {date}."
            )

        new_match_ids = [
            match_id
            for match_id in current_match_ids
            if match_id not in scanned_match_ids
        ]

        for match_id in new_match_ids:
            snapshot = capture_match_row(match_id)

            if snapshot is None:
                capture_failures[match_id] = (
                    capture_failures.get(match_id, 0) + 1
                )
                if capture_failures[match_id] >= 3:
                    scanned_match_ids.add(match_id)
                    print(
                        f"Warning: could not inspect match row {match_id} "
                        "after 3 scan attempts."
                    )
                continue

            scanned_match_ids.add(match_id)

            if not snapshot["isFavourite"]:
                continue

            competition_name = snapshot["competition"]
            region_name = snapshot["region"]

            # Fall back to the full live page source if the JavaScript header
            # lookup could not associate this row with its league section.
            if not competition_name or not region_name:
                current_page_soup = BeautifulSoup(
                    driver.page_source, "html.parser"
                )
                current_match = current_page_soup.find(id=match_id)
                if current_match is not None:
                    try:
                        competition_name, region_name = (
                            get_competition_and_region_for_match(current_match)
                        )
                    except RuntimeError:
                        pass

            if not competition_name or not region_name:
                raise RuntimeError(
                    "Could not identify the competition and region for "
                    f"favourited match {match_id}. The league header may not "
                    "be present in Flashscore's current DOM."
                )

            match_soup = BeautifulSoup(snapshot["html"], "html.parser")
            match_div = match_soup.find("div", class_="event__match")
            if match_div is None:
                print(
                    f"Warning: match row {match_id} disappeared during capture."
                )
                continue

            match_div["data-competition-name"] = competition_name
            match_div["data-region-name"] = region_name
            match_div["data-date-day"] = date
            favourite_matches_by_id[match_id] = match_div

        # Re-read IDs after the batch. Scrolling the last rendered row can
        # trigger Flashscore to append/render another batch of fixtures.
        latest_match_ids = get_event_match_ids(driver)
        if not latest_match_ids:
            break

        scroll_past_last_match(latest_match_ids[-1])

        try:
            WebDriverWait(driver, 2).until(
                lambda browser: any(
                    match_id not in scanned_match_ids
                    for match_id in get_event_match_ids(browser)
                )
            )
            consecutive_empty_passes = 0
        except TimeoutException:
            consecutive_empty_passes += 1
            if consecutive_empty_passes >= 3:
                break

    else:
        print(
            f"Warning: reached the {maximum_passes}-pass scan limit on {date}."
        )

    print(
        f"Scanned {len(scanned_match_ids)} match rows on {date}; "
        f"found {len(favourite_matches_by_id)} favourited matches."
    )

    # Fetch round names only after collecting the rows, so opening detail tabs
    # cannot interrupt the lazy-loading scan of the main fixture list.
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
        time_element = fixture.find("div", class_="event__time")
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

        # Check if there was a first leg. Keep the existing score orientation.
        home_score = None
        away_score = None

        info_icon = fixture.find(
            "svg", attrs={"data-testid": "wcl-icon-settings-info-rounded"}
        )

        if info_icon is not None:
            aria_label = info_icon.get("aria-label", "")
            first_leg = re.search(
                r"First leg result:\s*(\d+)-(\d+)", aria_label
            )
            if first_leg is not None:
                home_score, away_score = first_leg.group(1), first_leg.group(2)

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
            if (
                fixture.home_score is not None
                or fixture.away_score is not None
            ):
                score_str = f" ({fixture.home_score}-{fixture.away_score})"
            else:
                score_str = ""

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
