import datetime, hmac, os, uvicorn, locale, requests, icalendar, recurring_ical_events
from fastapi import FastAPI, HTTPException, Depends, Request, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Annotated, Tuple, List
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(swagger_ui_parameters={"persistAuthorization": True})

CALENDAR_URL = os.environ["CALENDAR_URL"]

# Authorization token used for the display
AUTHORIZATION_TOKEN = os.environ["AUTHORIZATION_TOKEN"]

# Share token for the calendar feed, passed as a query parameter because
# calendar apps cannot send an Authorization header
CALENDAR_TOKEN = os.environ["CALENDAR_TOKEN"]

TOBIS_KOCHBUCH_URL = os.environ.get("TOBIS_KOCHBUCH_URL", None)

SHOPPING_LIST_URL = os.environ.get("SHOPPING_LIST_URL", None)
SHOPPING_LIST_TOKEN = os.environ.get("SHOPPING_LIST_TOKEN", None)

KEYCLOAK_BASE_URL = os.environ.get("KEYCLOAK_BASE_URL", None)
KEYCLOAK_REALM = os.environ.get("KEYCLOAK_REALM", None)
KEYCLOAK_CLIENT_ID = os.environ.get("KEYCLOAK_CLIENT_ID", None)
KEYCLOAK_CLIENT_SECRET = os.environ.get("KEYCLOAK_CLIENT_SECRET", None)
KEYCLOAK_GROUP_ID = os.environ.get("KEYCLOAK_GROUP_ID", None)


class TokenAuthenticationScheme(HTTPBearer):
    def __init__(self, auto_error: bool = True):
        super(TokenAuthenticationScheme, self).__init__(auto_error=auto_error)

    async def __call__(self, request: Request):
        credentials: HTTPAuthorizationCredentials = await super(
            TokenAuthenticationScheme, self
        ).__call__(request)
        if not credentials:
            raise HTTPException(status_code=403, detail="Invalid authorization code.")

        if not credentials.scheme == "Bearer":
            raise HTTPException(
                status_code=403, detail="Invalid authentication scheme."
            )

        if not credentials.credentials == AUTHORIZATION_TOKEN:
            raise HTTPException(status_code=403, detail="Invalid token.")

        return credentials.credentials


tokenScheme = TokenAuthenticationScheme()

locale.setlocale(locale.LC_TIME, "de_DE.UTF-8")


@app.get("/")
def read_root():
    return "WG-API v1.1.0"


def get_mealcount_names(
    members: List[Tuple[str, str, int]] | None = None,
) -> Tuple[str, str, str, str]:
    if members is None:
        _, members = get_group_name_and_members_from_keycloak()
    members_tuple = get_group_members_in_tuple(members)
    return (
        members_tuple[0][1],
        members_tuple[1][1],
        members_tuple[2][1],
        members_tuple[3][1],
    )


def get_group_members_in_tuple(
    members: List[Tuple[str, str, int]],
) -> Tuple[Tuple[str, str], Tuple[str, str], Tuple[str, str], Tuple[str, str]]:
    members_tuple = [("", ""), ("", ""), ("", ""), ("", "")]
    for member in members:
        username, first_name, display_index = member
        if display_index < 0 or display_index > 3:
            continue
        members_tuple[display_index] = (username, first_name)

    return tuple(members_tuple)


def get_group_name_and_members_from_keycloak() -> (
    Tuple[str, List[Tuple[str, str, int]]]
):
    # Get a short-lived access token using the static client secret
    token_response = requests.post(
        f"{KEYCLOAK_BASE_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": KEYCLOAK_CLIENT_ID,
            "client_secret": KEYCLOAK_CLIENT_SECRET,
        },
        timeout=10,
    )
    token_response.raise_for_status()

    access_token = token_response.json()["access_token"]

    # Fetch name of the group
    group_response = requests.get(
        f"{KEYCLOAK_BASE_URL}/admin/realms/{KEYCLOAK_REALM}/groups/{KEYCLOAK_GROUP_ID}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    group_response.raise_for_status()
    group_name = group_response.json().get("name")

    # Fetch members of the permitted group
    members_response = requests.get(
        f"{KEYCLOAK_BASE_URL}/admin/realms/{KEYCLOAK_REALM}/groups/{KEYCLOAK_GROUP_ID}/members",
        headers={
            "Authorization": f"Bearer {access_token}",
        },
        timeout=10,
    )
    members_response.raise_for_status()

    members = []
    for member in members_response.json():
        if (
            not member.get("attributes")
            or not member["attributes"].get("wg-display-index")
            or len(member["attributes"]["wg-display-index"]) == 0
        ):
            continue

        members.append(
            (
                member["username"],
                member["firstName"],
                int(member["attributes"]["wg-display-index"][0]),
            )
        )

    return (group_name, members)


@app.get("/mealcount/names")
def read_mealcount_names(
    _: Annotated[str, Depends(tokenScheme)],
) -> Tuple[str, str, str, str]:
    try:
        return get_mealcount_names()
    except requests.RequestException:
        raise HTTPException(status_code=400, detail="Error")


@app.post("/mealcount")
def update_mealcount(
    to_insert: Tuple[int, int, int, int], _: Annotated[str, Depends(tokenScheme)]
):
    if len(to_insert) != 4 or any(not isinstance(x, int) for x in to_insert):
        raise HTTPException(status_code=400, detail="Invalid request")

    keycloak_group_name, keycloak_group_members_list = (
        get_group_name_and_members_from_keycloak()
    )
    keycloak_group_members = get_group_members_in_tuple(keycloak_group_members_list)

    push_mealcount_to_shopping_list(
        to_insert, keycloak_group_name, keycloak_group_members
    )


def push_mealcount_to_shopping_list(
    counts: Tuple[int, int, int, int],
    keycloak_group_name: str,
    keycloak_group_members: Tuple[
        Tuple[str, str], Tuple[str, str], Tuple[str, str], Tuple[str, str]
    ],
):
    if SHOPPING_LIST_URL is None or SHOPPING_LIST_TOKEN is None:
        return

    body = {
        "counts": [
            {"user": member[0], "count": count}
            for member, count in zip(keycloak_group_members, counts)
        ]
    }
    body["group"] = keycloak_group_name

    try:
        response = requests.post(
            f"{SHOPPING_LIST_URL}/api/meals",
            json=body,
            headers={"Authorization": f"Bearer {SHOPPING_LIST_TOKEN}"},
            timeout=5,
        )
    except requests.RequestException as e:
        print("Failed to reach the shopping list: ", e)
        return

    if response.status_code != 200:
        print("Shopping list rejected the mealcount: ", response.status_code)


def get_calendar_events(
    start: datetime.datetime, end: datetime.datetime
) -> List[icalendar.Event]:
    """Download the calendar and return all (expanded) events overlapping [start, end)."""
    response = requests.get(CALENDAR_URL, timeout=10)
    response.raise_for_status()
    calendar = icalendar.Calendar.from_ical(response.content)

    return [
        event
        for event in recurring_ical_events.of(calendar).between(start, end)
        if str(event.get("STATUS", "")).upper() != "CANCELLED"
    ]


def get_assignees(summary: str) -> List[str]:
    """Names in front of the colon, e.g. "Jonas, Dorian: Bad" -> ["Jonas", "Dorian"]."""
    if ":" not in summary:
        return []
    names = summary.split(":", 1)[0]
    return [name.strip() for name in names.split(",") if name.strip()]


def is_all_day(event: icalendar.Event) -> bool:
    start = event["DTSTART"].dt
    return isinstance(start, datetime.date) and not isinstance(
        start, datetime.datetime
    )


def create_alarm(
    description: str, trigger: datetime.timedelta, related_to_end: bool = False
) -> icalendar.Alarm:
    alarm = icalendar.Alarm()
    alarm.add("ACTION", "DISPLAY")
    alarm.add("DESCRIPTION", description)
    alarm.add(
        "TRIGGER", trigger, parameters={"RELATED": "END"} if related_to_end else {}
    )
    return alarm


@app.get("/events/reminder.ics")
def events_ical(token: str, name: str | None = None) -> Response:
    """Calendar feed with a reminder one day before each event.

    If name is given, only events assigned to that person are included."""
    if not hmac.compare_digest(token.encode(), CALENDAR_TOKEN.encode()):
        raise HTTPException(status_code=403, detail="Invalid token.")

    now = datetime.datetime.now().astimezone()
    events = get_calendar_events(
        now - datetime.timedelta(days=7), now + datetime.timedelta(days=60)
    )

    calendar = icalendar.Calendar()
    calendar.add("PRODID", "-//WG-Display//Reminders//DE")
    calendar.add("VERSION", "2.0")

    for event in events:
        assignees = get_assignees(str(event.get("SUMMARY", "")))
        if name is not None and name.casefold() not in (
            assignee.casefold() for assignee in assignees
        ):
            continue

        # Every occurrence becomes a standalone event: unique UID, no RECURRENCE-ID
        # (its master event is not part of this feed)
        recurrence_id = event.pop("RECURRENCE-ID", None)
        if recurrence_id is not None:
            event["UID"] = f"{event['UID']}_{recurrence_id.to_ical().decode()}"

        # Replace the feed's own alarms with our reminders
        event.subcomponents = [
            component
            for component in event.subcomponents
            if not isinstance(component, icalendar.Alarm)
        ]
        description = event.get("SUMMARY", "Reminder")

        # One day before the start
        event.add_component(create_alarm(description, datetime.timedelta(days=-1)))

        # On the last day, in case the chore is not done yet. DTEND of an all-day
        # event is the midnight after its last day, so -14h is 10:00 on the last day.
        if is_all_day(event):
            event.add_component(
                create_alarm(
                    description, datetime.timedelta(hours=-14), related_to_end=True
                )
            )

        calendar.add_component(event)

    return Response(calendar.to_ical(), media_type="text/calendar")


class EventsResponse(BaseModel):
    events: List[str]
    mealcountNames: Tuple[str, str, str, str]
    mealPlannedToday: str | None
    secondsUntilMidnight: int
    day: int
    month: int
    dayString: str


def get_event_names() -> List[str]:
    morning = datetime.datetime.now().astimezone().replace(hour=12, minute=0, second=0)
    evening = datetime.datetime.now().astimezone().replace(hour=13, minute=0, second=0)

    eventNames = []

    for event in get_calendar_events(morning, evening):
        eventName = str(event.get("SUMMARY", ""))

        if ":" in eventName:
            names, task = eventName.split(":", 1)
            eventName = f"{task.strip()}: {names.strip()}"

        eventNames.append(eventName)

    return eventNames


def get_meal_planned_today(group_name: str) -> str | None:
    if TOBIS_KOCHBUCH_URL is None:
        return None

    plannedTodayResponse = requests.get(
        f"{TOBIS_KOCHBUCH_URL}/recipe/planned-today",
        headers={"x-forwarded-roles": f"group:{group_name}"},
        timeout=5,
    )
    if plannedTodayResponse.status_code != 200:
        return None

    return plannedTodayResponse.json().get("title", None)


@app.get("/motd")
def message_of_the_day(_: Annotated[str, Depends(tokenScheme)]) -> EventsResponse:
    eventNames = get_event_names()
    groupName, members = get_group_name_and_members_from_keycloak()
    mealcountNames = get_mealcount_names(members)
    mealPlannedToday = get_meal_planned_today(groupName)

    now = datetime.datetime.now().astimezone()
    midnight = (
        datetime.datetime.now().astimezone().replace(hour=23, minute=59, second=59)
    )
    secondsUntilMidnight = (midnight - now).seconds

    return {
        "events": eventNames,
        "mealcountNames": mealcountNames,
        "mealPlannedToday": mealPlannedToday,
        "day": now.day,
        "month": now.month,
        "dayString": now.strftime("%A"),
        "secondsUntilMidnight": secondsUntilMidnight,
    }


def main():
    pass


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000)
