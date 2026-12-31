# Job screening rules

**Version:** 1 · 2026-01-01

Copy this file to `rulebook.md` in your files folder (`%USERPROFILE%\Job Watch`) and edit the
copy. This example is for a made-up gardener in Springfield, Illinois. The rules are yours to
change: replace the jobs, the pay, the places, and the gaps with your own.

- **Claude reads sections 1 to 5**, word for word, and judges each posting by them.
- **The program reads section 6.** Claude never sees it.
- Keep the six numbered headings and the `**Version:**` line. Raise the version number when a
  rule's meaning changes: every result records it.
- Keep sections 1 to 5 under about 20,000 characters. Windows limits how much can be sent.

---

## 1. How to read a posting

- **Core or preferred, by meaning.** Judge each requirement by its wording, not by the heading
  it sits under. "Must," "required," and minimum years read as core. "Preferred," "a plus," and
  "nice to have" read as preferred.
- **Unclear requirements** count as core. Mark them ambiguous.
- **Quote the line** that triggered every result other than Pass, and every flag, word for word.
- **Ignore boilerplate:** equal-opportunity statements, benefits lists, and company history.
- **Never estimate.** Pay that isn't stated is "Not listed." Travel that isn't stated is Pass.
- **Not covered by these rules** makes the job Check, with a one-line reason. Only these count:
  - A rule can't be applied, such as pay with no top figure, or a title and duties that describe
    different jobs.
  - The posting requires a license, certification, or other credential that no rule below
    covers.
- **Never "not covered":** preferred items, years of experience in general, values statements,
  application dates, and anything a rule below already judges.

---

## 2. Labels

| Label | When |
|---|---|
| Strong | Every item in section 3 is Pass |
| Check | At least one item is Check, and none is Outside |
| Outside | Any item is Outside |

A job in the Deprioritized family (section 5) is Check at most.

---

## 3. Fit items

### Level

| Pass | Check | Outside |
|---|---|---|
| Head Gardener, Garden Manager, Program Manager, or above | Senior Gardener, Horticulturist, or another role that leads no one | (none) |

For `level_class`: a role that leads no one is "IC". A Head Gardener or a manager is "Manager". A
senior manager is "Sr. Manager". A director or above is "Director and above".

### Comp (base pay, as posted)

| Pass | Check | Outside |
|---|---|---|
| Midpoint at or above $60,000, or "Not listed" | Midpoint under $60,000, top at or above $60,000 | Top under $60,000 |

- **Hourly pay:** multiply by 2,080 for a yearly figure.
- **Contract rate:** if the job is a contract, it doesn't state benefits, and it pays under $36 an
  hour, set the contract-rate flag. The flag doesn't change the label.

### Travel

| Pass | Check | Outside |
|---|---|---|
| Not stated, or 10% or less | 11% to 25%, or "up to" more than 25% | More than 25% is required |

### Location

| Pass | Check | Outside |
|---|---|---|
| Remote within the US and open to Illinois · in the home area | (none) | On site or hybrid outside the home area · remote, but closed to Illinois |

The posting's facts say whether the job is in the home area.

### Engagement (setting: `engagement_mode`)

| Engagement | `contract_ok` | `direct_hire_only` |
|---|---|---|
| Full-time employee, or not stated | Pass | Pass |
| Contract, seasonal, or contract-to-hire | Check | Outside |
| Part-time | Outside | Outside |

### Known gaps

Experience this gardener doesn't have.

| Gap | Core | Preferred only |
|---|---|---|
| Golf course turf management | Outside | Flag |
| Commercial greenhouse automation | Outside | Flag |

---

## 4. Company list

The program checks the company list in section 6 by itself, using only the company's name. Don't
judge the company, and don't mention it in a result.

---

## 5. Role families

Choose the family that fits the job's core duties, not only its title. Keep a row named
Deprioritized.

| Family | Titles and notes |
|---|---|
| **Primary** | Leading a public or botanical garden: Head Gardener, Garden Manager, Director of Horticulture |
| **Secondary** | Community garden and education programs: Garden Program Manager |
| **Tertiary** | Grounds management for a campus, a park, or a museum |
| **Deprioritized** | Landscape sales, lawn care routes, and everything else |

---

## 6. Settings (read by the program)

Text after `#` is a comment. A setting the program doesn't know is an error, so a misspelled one
can't be ignored without a word.

```toml
engagement_mode = "contract_ok"     # "contract_ok": searches ask for full-time and contract jobs
                                    # "direct_hire_only": searches ask for full-time jobs only
ambiguous_core_exclusion = "Check"  # what an Outside from an unclear requirement becomes

[title_filter]
# Checked before Claude is called, so a rejected title costs nothing. Whole words or phrases,
# in any case. A title needs at least one "include" entry and no "exclude" entry. With no
# "include" entries, every title is rejected.
include = ["garden", "gardens", "gardener", "horticulture", "horticulturist", "grounds"]
exclude = ["intern", "internship", "assistant", "seasonal", "sales", "volunteer"]

[location_filter]
# A posting passes if it's remote, in the home area, has no location, or its text has one of
# remote_words. The home area is one US state, and the places and counties you list in it.
# For remote jobs only: home_state = "", home_counties = [], home_places = [].
home_state = "IL"
home_counties = ["Sangamon"]
home_places = ["Springfield", "Chatham", "Pawnee", "Sherman", "Riverton"]
remote_words = ["remote", "work from home", "telecommute"]

# Companies you don't want. A job from a listed company is Outside, whatever its label would
# have been. Only the posting's company name is compared, never its text, so a mention such as
# "we work with ..." doesn't count. If a staffing firm posts the job, only the firm's name is seen.
#
#   names   match as whole words: "example widgets" matches "Example Widgets, Inc."
#   fuzzy   the same, and also close misspellings. Best for longer names
#
# A name without an ending such as "Inc." also matches longer names: "summit" matches "Summit
# Dental". To match one company only, include the ending: "Summit, Inc." matches "Summit" and
# "Summit LLC", but not "Summit Dental".
# A number code before the name, as in "020 Summit, Inc.", is ignored. A number that belongs to
# the name can be ignored too: "Lanterns, Inc." also matches "84 Lanterns".
# To have no list, delete the entries but keep the [companies] line.
[companies]

[companies."Example Widgets"]
names = ["example widgets", "ew holdings"]
fuzzy = ["example widgets"]

[companies."Sample Bakery"]
names = ["sample bakery"]
fuzzy = []
```
