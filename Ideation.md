# 🗽 Event Finder

## 🧭 Product idea

Help adults who are new to New York City find something to do and meet people they can do it with. A newcomer can discover a public event or a place worth visiting, connect with people who share their interests, and turn a loose idea into a small meetup with a confirmed time and place.

**First use case.** Someone who just moved to Brooklyn wants to meet people over a low-cost Saturday activity. They find a park walk, save it, and connect with another newcomer who likes walking. The organizer proposes two times, the invitees vote, and everyone can RSVP once the organizer confirms a time.

Start with friendship and small-group outings. Design discovery for all five NYC boroughs and seed Brooklyn for the first demo. Dating, identity or background verification, and live reservations are later product decisions.

### From browsing to a confirmed meetup

```mermaid
flowchart TD
    Browse["Browse the list or map"] --> Save["Save an event or place"]
    Save --> Connection{"Already connected to someone to invite?"}
    Connection -->|Yes| Propose["Propose a meetup with two or three times"]
    Connection -->|No| Suggest["Find people with shared interests"]
    Suggest --> Request["Send a connection request"]
    Request -->|Both people opt in| Propose
    Propose --> Vote["Invitees vote for times that work"]
    Vote --> Confirm["Organizer confirms a time"]
    Confirm --> RSVP["Participants RSVP and can export the meetup"]
```

## 🔎 MVP requirements

| Area | First release |
| --- | --- |
| Onboarding | Ask for a display name, preferred boroughs, interests, availability, and a typical budget. Let people skip optional fields, edit preferences, and opt into appearing in people discovery. Borough preferences are enough to browse listings. |
| Event and place discovery | Show upcoming events and places to visit in a list and on a map. Include parks, cafés, museums, and community venues. Filter by borough, activity, cost, and date for events. Show the source, location, schedule when applicable, and a photo, rating, or review excerpt when available. Use the source link for public event registration. |
| Favorites | Save events and places to a private list. Start a meetup from a saved listing. Label past events in favorites and prevent their use as upcoming activities. |
| People discovery | Rank discoverable profiles using shared interests, borough preferences, and overlapping availability. Explain each suggestion in plain language, such as “You both like weekend walks in Brooklyn.” Create a connection once both people opt in. |
| Meetup planning | An organizer picks a public meeting place or event, proposes two or three times, and invites connections to a private planning page. Invitees can accept or decline and vote for every time that works. The organizer sees vote counts and confirms one proposed time, including when there is a tie. |
| Confirmation | Show the confirmed time, public meeting point, and RSVP status. Keep poll votes and RSVPs separate. Show cancellations and let participants export confirmed meetups to their calendars. |

### Matching and discovery rules

| What the user is looking for | Filtering and ranking | What the user sees |
| --- | --- | --- |
| Upcoming events | Apply selected filters, then sort by soonest start. | Event time, location, and a source link for registration. |
| Places to visit | Apply selected filters, then rank by interest relevance. | Venue details, with photos, ratings, reviews, and accessibility information when available. |
| People to meet | Exclude blocked and non-discoverable profiles. Rank by shared interests, then shared boroughs, then overlapping availability. Treat missing preferences as unknown. | A reason based on information both people have chosen to share, such as “You both like weekend walks in Brooklyn.” |

Label unknown prices and omit those listings while a cost filter is active. Keep the list usable without a map or precise location. Attribute accessibility details to the listing source.

Keep the questionnaire short. Add optional questions about time in the city, group size, walking pace, or accessibility needs when they help people choose an outing. Use stated interests and practical preferences for MVP ranking. Before adding demographic fields or clustering, define the user benefit and compare opt-in results with the simple ranking.

## 🗳️ Meetup workflow

### Invitations, voting, and confirmation

```mermaid
sequenceDiagram
    actor Organizer
    participant App as Event Finder
    actor Invitee
    Organizer->>App: Pick a venue and propose two or three times
    Organizer->>App: Invite a mutual connection
    App-->>Invitee: Show the private invitation
    alt Invitee accepts
        Invitee->>App: Accept and vote for every time that works
        App-->>Organizer: Show vote totals for each time
        opt Invitee changes availability
            Invitee->>App: Update ballot while the poll is open
        end
        Organizer->>App: Confirm a future option
        App-->>Invitee: Show confirmed time and meeting point
        Invitee->>App: RSVP
    else Invitee declines
        Invitee->>App: Decline invitation
        App-->>Organizer: Show declined response
    end
```

### Meetup states

```mermaid
stateDiagram-v2
    state "Polling" as Polling
    state "Confirmed" as Confirmed
    state "Cancelled" as Cancelled
    [*] --> Polling: Organizer opens poll
    Polling --> Confirmed: Organizer confirms a future option
    Polling --> Cancelled: Organizer cancels the poll
    Confirmed --> Cancelled: Organizer cancels the meetup
```

| Action | Who can do it | Rule |
| --- | --- | --- |
| View a private meetup | Organizer and invitees | Check access even when someone opens a direct link. |
| Invite participants | Organizer | Invite mutual connections to a plan at a public venue. |
| Vote or change a vote | Accepted invitees | Store one ballot per invitee with one or more selected times. Lock time options once voting begins. |
| Confirm a time | Organizer | Choose from future options, including when there is a tie. Save the selected time and close voting in one transaction. |
| RSVP or export to calendar | Accepted invitees can RSVP. Participants can export. | Use the confirmed time. A vote records availability, and an RSVP records attendance intent. |
| Cancel a meetup | Organizer | Show the cancellation to invitees. Create a new poll if the options need to change after voting starts. |

For meetups tied to a scheduled event, display the event start alongside the proposed meeting times. Keep favorites and exact availability private. Let people choose which profile fields they share. For a public pilot, require sign-in and add blocking, reporting, operator review, and account deletion.

## 🏗️ Technical design

Use one TypeScript web app with Next.js and SQLite for the local demo. Keep listing import, matching, and meetup state changes in server modules so the regular interface and assistant can use the same rules. Seed listings, photos with usable rights, sample reviews, and demo profiles. Add a source adapter when integrating live listings. Keep source credentials and the language model client on the server.

### System architecture

```mermaid
flowchart TB
    Browser["Browser: discovery, planning, and assistant"]
    subgraph Server["Next.js server"]
        App["App routes and access checks"]
        Discovery["Listing search and profile matching"]
        Meetups["Invitations, polls, and RSVPs"]
        Assistant["Assistant orchestration"]
        Import["Listing import"]
        App --> Discovery
        App --> Meetups
        App --> Assistant
        Assistant -->|Search and retrieve evidence| Discovery
        Assistant -->|Read authorized meetup context| Meetups
    end
    Seeds["Seed data"] --> Import
    Provider["Future listing provider"] -.-> Import
    Browser --> App
    Import --> Database[("SQLite")]
    Discovery --> Database
    Meetups --> Database
    Assistant <-->|Model request and response| Model["Language model"]
```

| Component | Responsibility |
| --- | --- |
| Browser | Render the list and map, collect meetup proposals and votes, and show drafts for review. |
| App routes | Authenticate the user where required, check access, and route reads and writes to shared server modules. |
| Discovery and import | Normalize source records, apply filters and ranking, and retrieve listing and review evidence. |
| Meetup service | Enforce participant permissions, state transitions, and one ballot per invitee. Process confirmed actions and their retries. |
| Assistant orchestration | Request model output using authorized context, validate evidence references, and hand off confirmed actions to the app. |

### Data model

| Record | Essential fields |
| --- | --- |
| Profile | User ID, display name, interests, preferred boroughs, availability, budget, discoverability, shared profile fields |
| Listing | Stable ID, type (`event` or `place`), title, categories, borough, address, coordinates, event times when applicable, price when known, source URL, last checked time, optional photo and rating with attribution |
| Review | Listing ID, text, source reference, date when known |
| Favorite | User ID and listing ID |
| Connection | Pair of user IDs, requesting user, and acceptance status. Store blocks as separate records so they also work between people who have never connected. |
| Meetup | Organizer, source listing or public meeting place, title, state, selected option when confirmed |
| Time option | Meetup ID and proposed start time |
| Invitation | Meetup ID, invitee ID, and invitation response |
| Ballot and selections | Invitation ID and one or more selected option IDs from the same meetup |
| RSVP | Invitation ID and attendance response |

```mermaid
erDiagram
    PROFILE ||--o{ MEETUP : organizes
    LISTING o|--o{ MEETUP : supplies
    MEETUP ||--|{ TIME_OPTION : proposes
    MEETUP ||--o{ INVITATION : includes
    PROFILE ||--o{ INVITATION : receives
    INVITATION ||--o| BALLOT : permits
    BALLOT ||--|{ BALLOT_SELECTION : contains
    TIME_OPTION ||--o{ BALLOT_SELECTION : receives
    INVITATION ||--o| RSVP : records
```

Store scheduled times as UTC instants and display them in `America/New_York`. Use unique constraints for favorites, connection pairs, invitations, and ballots. Check access and state changes on the server, including direct links and requests made after a poll closes.

## 🤖 Assistant capabilities

| Capability | Behavior |
| --- | --- |
| Outing guide | Turn “a quiet, free place for a Saturday walk” into search filters, retrieve matching listings, and explain the shortlist from available facts and stated preferences. Surface unknown prices, schedules, or accessibility details. |
| Review summaries | Summarize practical themes such as crowding, noise, or seating. Link to supporting reviews, show how many reviews were available, and distinguish recurring patterns from individual opinions. Flag sparse or mixed evidence. |
| Connection and scheduling | After a mutual connection, draft an invitation and suggest times when participants have opted to use their availability for scheduling. Show suggested times without exposing complete schedules. Let the user edit the recipient, message, and proposed times before sending. A swipe can become another way to express interest if people discovery benefits from it. |
| Booking | Start with a link to the venue or event booking page. Demo booking with a simulated provider. Before any future live reservation or purchase, show the venue, time, party size, total price, and cancellation terms. Require confirmation for that exact action. |

Give the assistant access only to information and actions available to the signed-in user. Treat imported reviews and listing descriptions as source material. Validate model-generated references against retrieved records. Use regular search and planning when the model times out or returns invalid output. Keep sending and booking behind application actions that require user confirmation and handle retries without duplicating the action.

### Review-based recommendation

```mermaid
flowchart TD
    Ask["User asks for an outing"] --> Filters["Apply request filters to listing search"]
    Filters --> Evidence{"Any matching listings?"}
    Evidence -->|No| Empty["Show available filters to revise"]
    Evidence -->|Yes| Review["Retrieve listing facts and available reviews"]
    Review --> Draft["Draft a shortlist with evidence references"]
    Draft --> Check{"Response valid and supported?"}
    Check -->|Yes| Show["Show recommendations, source links, and unknowns"]
    Check -->|Invalid output or timeout| Manual["Show regular search results"]
```

### Invitation draft and approval

```mermaid
sequenceDiagram
    actor Organizer
    participant Assistant
    participant App as Event Finder
    Organizer->>Assistant: Draft an invitation for a mutual connection
    Assistant->>App: Read permitted connection and scheduling details
    App-->>Assistant: Return approved context and eligible times
    Assistant-->>Organizer: Show editable recipient, message, and times
    alt Organizer confirms the final invitation
        Organizer->>App: Confirm exact invitation
        App->>App: Recheck permissions and handle retries
        App-->>Organizer: Show the send result
    else Organizer leaves without confirming
        Organizer->>Organizer: Continue planning
    end
```

## 🛠️ Implementation plan

| Phase | What to build | Completion check |
| --- | --- | --- |
| **1 · Seeded discovery** | Set up the app and schema. Add onboarding, cards, filters, pins, and favorites. | Find a Brooklyn park in the list and on the map, open its source, and see it in favorites after reloading. |
| **2 · Social workflow** | Add people suggestions, mutual connections, invitations, polls, confirmations, RSVPs, and calendar export. | Run the flow with two demo accounts. Cover changing a vote, a tie, cancellation, and calendar times. Verify that an unrelated account cannot open the private page. |
| **3 · Assistant** | Add outing guidance and review summaries, then invitation drafting. Seed clear, mixed, and missing review evidence. | Trace recommendations to sources, fall back to manual flows during a model failure, and confirm that a retried send creates one invitation. |
| **4 · Public pilot** | Verify that one live source supports the required fields and display permissions. Add freshness and duplicate handling, account controls, and moderation. | Confirm that imports handle stale and duplicate listings. Use pilot feedback to prioritize group chat, notifications, swipes, or reservations. Expand borough coverage as listing quality improves. |

### Open decisions

- Which listing source offers useful coverage of local events and free or low-cost venues? Compare a small sample of real listings before committing to an integration.
- Where do organizers lose time once an event is proposed? Use that feedback to prioritize scheduling help, shared messages, or venue booking.
- Where do newcomers need more confidence before meeting? If verification helps, evaluate an opt-in provider flow that stores only the check status and date and explains what was checked. Explore dating as a separate opt-in experience if users ask for it.

## 📊 Success measures

| Measure | How to evaluate it |
| --- | --- |
| Activation | Share of onboarded users who save a listing or send a connection request. |
| Meetup conversion | Share of polls that lead to a confirmed meetup and median time from first proposal to confirmation. |
| Assistant quality | Share of evaluated recommendations that respect filters and cite supporting evidence. Include mixed and sparse reviews, model failures, and retries of confirmed actions in the evaluation. |

Use the first pilot to establish baselines. For the demo, success is a complete flow from finding a place to confirming a meetup, with a sourced recommendation and a private planning page.
