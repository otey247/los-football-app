import { expect, test } from "@playwright/test"
import type { ClinchResponse, ClinchTeam } from "../src/lib/footballApi"

test.use({ storageState: { cookies: [], origins: [] } })

const team = (id: number, display_name: string): ClinchTeam => ({
  roster_id: id,
  display_name,
  wins: 7,
  losses: 6,
  ties: 0,
  points_for: 1400,
  points_against: 1410,
  reference_points_for: 1500,
  reference_points_against: 1510,
  games_remaining: 1,
  max_possible_wins: 8,
  status: "in_contention",
  division: null,
  clinch_magic_number: null,
  if_scores_hold: "eliminated",
})
const teams = [
  team(1, "Najee See Me"),
  { ...team(2, "Rival"), reference_points_for: 1510.25 },
  team(3, "Other Team"),
  {
    ...team(4, "Safe Team"),
    status: "clinched" as const,
    if_scores_hold: "clinched" as const,
  },
]
const fixture: ClinchResponse = {
  through_week: 13,
  playoff_teams: 2,
  playoff_start: 15,
  standings_complete: true,
  analysis_available: true,
  analysis_reason: null,
  division_count: 0,
  median_enabled: false,
  live_week: 14,
  selected_roster_id: 1,
  events: [
    {
      week: 14,
      roster_id: 1,
      opponent_roster_id: 3,
      current_points: 100,
      opponent_current_points: 110,
    },
    {
      week: 14,
      roster_id: 2,
      opponent_roster_id: 4,
      current_points: 110.25,
      opponent_current_points: 100,
    },
  ],
  score_thresholds: [
    { roster_id: 2, pf_delta_to_tie: 10.25, pa_delta_to_tie: -2 },
  ],
  paths: [
    {
      outcomes: "WL",
      qualification: "guaranteed",
      record_ahead: [],
      record_tied: [],
    },
    {
      outcomes: "WW",
      qualification: "tiebreaker",
      record_ahead: [4],
      record_tied: [2],
    },
  ],
  paths_complete: true,
  path_reason: null,
  teams,
}

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("access_token", "test-token")
    localStorage.setItem(
      "los_leagues",
      JSON.stringify([{ id: "fixture", name: "Fixture League" }]),
    )
    localStorage.setItem("sleeper_league_id", "fixture")
  })
  await page.route("**/api/v1/users/me", (route) =>
    route.fulfill({
      json: {
        id: "00000000-0000-0000-0000-000000000001",
        email: "admin@example.com",
        is_active: true,
        is_superuser: true,
      },
    }),
  )
  await page.route("**/api/v1/sleeper/league-info**", (route) =>
    route.fulfill({
      json: {
        league: { name: "Fixture League" },
        users: [],
        rosters: [],
        nfl_state: { week: 14 },
      },
    }),
  )
  await page.route("**/api/v1/matchup/win-probability**", (route) =>
    route.fulfill({
      json: { week: 14, matchups: [] },
    }),
  )
})

test("selects a team, shows live uncertainty and exact score conditions", async ({
  page,
}) => {
  await page.route("**/api/v1/matchup/clinch-scenarios**", (route) => {
    const id = new URL(route.request().url()).searchParams.get("roster_id")
    return route.fulfill({
      json:
        id === "4"
          ? {
              ...fixture,
              selected_roster_id: 4,
              paths: [
                {
                  outcomes: "**",
                  qualification: "guaranteed",
                  record_ahead: [],
                  record_tied: [],
                },
              ],
            }
          : fixture,
    })
  })
  await page.goto("/matchups")
  await page.getByRole("tab", { name: "Clinch" }).click()
  await expect(
    page.getByRole("heading", { name: "What needs to happen" }),
  ).toBeVisible()
  await expect(
    page.getByText("If live scores hold: Out of the playoffs"),
  ).toBeVisible()
  await expect(
    page.getByText("Week 14: Win against Other Team").first(),
  ).toBeVisible()
  await expect(page.getByText("Week 14: Safe Team beats Rival")).toBeVisible()
  await expect(
    page.getByText(
      "Score more than 10.25 additional points above them to win on PF.",
    ),
  ).toBeVisible()
  await expect(page.getByText("All other results can vary.")).toHaveCount(0)
  await page.getByRole("combobox", { name: "Your team" }).click()
  await page.getByRole("option", { name: "Safe Team" }).click()
  await expect(
    page.getByText(
      "You qualify regardless of the remaining results and score tiebreakers.",
    ),
  ).toBeVisible()
  await expect(page.getByText("Qualify on tiebreakers")).toHaveCount(0)
})

test("does not imply qualification when the schedule is unavailable", async ({
  page,
}) => {
  await page.route("**/api/v1/matchup/clinch-scenarios**", (route) =>
    route.fulfill({
      json: {
        ...fixture,
        analysis_available: false,
        paths_complete: false,
        paths: [],
        path_reason: "Week 14 matchup data is incomplete or unavailable.",
        teams: teams.map((t) => ({ ...t, status: "unknown" })),
      },
    }),
  )
  await page.goto("/matchups")
  await page.getByRole("tab", { name: "Clinch" }).click()
  await expect(
    page.getByText("Week 14 matchup data is incomplete or unavailable."),
  ).toBeVisible()
  await expect(page.getByText("Unverified").first()).toBeVisible()
  await expect(page.getByText("Guaranteed with these results")).toHaveCount(0)
})
