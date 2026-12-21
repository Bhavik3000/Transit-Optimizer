import httpx
from datetime import datetime, timezone, timedelta

class CalendarService:
    @staticmethod
    async def get_upcoming_events(access_token: str):
        # We only want events from right now, up to 24 hours in the future
        now = datetime.now(timezone.utc).isoformat()
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

        url = f"https://www.googleapis.com/calendar/v3/calendars/primary/events"
        params = {
            "timeMin": now,
            "timeMax": tomorrow,
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": 10
        }
        
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json"
        }

        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(url, headers=headers, params=params)
                if response.status_code == 200:
                    data = response.json()
                    events = data.get("items", [])
                    
                    parsed_events = []
                    for event in events:
                        # All-day events (no dateTime) are not something you commute to.
                        start_time = event.get("start", {}).get("dateTime")
                        if not start_time:
                            continue
                        parsed_events.append({
                            "title": event.get("summary", "Busy"),
                            "start": start_time,
                            "end": event.get("end", {}).get("dateTime"),
                            "location": event.get("location"),
                        })
                        
                    return parsed_events
                else:
                    print(f"Google Calendar API error: {response.status_code}")
                    return []
            except Exception as e:
                print(f"Calendar fetch error: {e}")
                return []