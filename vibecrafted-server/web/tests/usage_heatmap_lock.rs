#![cfg(feature = "ssr")]

use leptos::prelude::*;
use vibecrafted_server_web::app::UsagePage;
use vibecrafted_server_web::theme::provide_theme_context;

#[test]
fn usage_heatmap_lock() {
    let html = usage_html();

    let heat = element_with_id(&html, "usage-chart-heat");
    assert!(
        heat.starts_with("<figure"),
        "heat figure was rewritten: {heat}"
    );
    assert!(
        heat.contains("id=\"usage-chart-heat\""),
        "rendered page lost the heat figure id"
    );
    assert!(
        html.contains("id=\"usage-chart-heat-title\""),
        "rendered heat figure lost its title"
    );
    assert!(
        html.contains("id=\"usage-chart-heat-plot\""),
        "rendered heat figure lost its plot"
    );
    assert_eq!(
        html.matches("id=\"usage-chart-heat\"").count(),
        1,
        "the heat figure must stay a single figure"
    );

    let hero = element_with_class(&html, "usage-hero-kicker");
    assert!(
        visible_text(&hero) == "Known tokens",
        "Known tokens hero was rewritten: {hero}"
    );
    let total = element_with_id(&html, "usage-total-tokens");
    assert!(
        total.starts_with("<dd"),
        "Known tokens total was rewritten: {total}"
    );
    assert!(
        html.contains("id=\"usage-hero-tokens\""),
        "rendered page lost the Known tokens hero figure"
    );

    let sidebar = region_from_class(&html, "server-sidebar", "</aside>");
    let usage_doors = anchors(sidebar)
        .into_iter()
        .filter(|(href, _)| href == "/usage")
        .collect::<Vec<_>>();
    assert_eq!(
        usage_doors.len(),
        1,
        "sidebar must have one Costs & usage door to /usage, found {usage_doors:?}"
    );
    assert_eq!(
        usage_doors[0].1, "Costs & usage",
        "Costs & usage door must point at /usage, found {usage_doors:?}"
    );
}

fn usage_html() -> String {
    let owner = Owner::new();
    owner.with(|| {
        leptos_meta::provide_meta_context();
        provide_theme_context();
        UsagePage().to_html()
    })
}

#[test]
fn usage_first_view_shows_every_agent_family_side_by_side() {
    let html = usage_html();
    let totals = html.find("class=\"usage-summary-grid\"").unwrap();
    let charts = html.find("class=\"usage-charts").unwrap();
    let quotas = html.find("data-quota-board").unwrap();
    assert!(
        totals < charts && charts < quotas,
        "totals, then charts, then the quota board"
    );
    assert!(!html[..charts].contains("quota-card"));
    // One grid holds every family; no accordion hides stale or absent agents.
    assert!(html.contains("id=\"quota-agents\""));
    assert!(!html.contains("quota-unavailable"));
    assert!(!html.contains("quota-unmeasured"));
    assert!(!html.contains("quota-card-compact"));
    assert!(html.contains("No agents reported yet"));
    // Raw source detail stays available, collapsed, per card.
    assert!(html.contains("Source and scope"));
    // Each region is its own bounded pane on the one-screen layout.
    assert_eq!(html.matches(" usage-pane\"").count(), 3);
    if let Some(path) = std::env::var_os("VIBECRAFTED_USAGE_HTML_ARTIFACT") {
        std::fs::write(path, &html).unwrap();
    }
}

#[test]
fn usage_charts_expose_scales_tooltips_metric_switch_and_drain_routing_controls() {
    let html = usage_html();
    for needle in [
        "id=\"usage-chart-heat-legend\"",
        "id=\"usage-chart-heat-tip\"",
        "id=\"usage-chart-cost-tip\"",
        "data-chart-metric=\"cost\"",
        "data-chart-metric=\"tokens\"",
        "data-chart-metric=\"rate\"",
        "id=\"quota-drain-banner\"",
        "id=\"quota-routing-strip\"",
        "data-routing-class=\"light\"",
        "data-routing-class=\"medium\"",
        "data-routing-class=\"heavy\"",
        "data-routing-class=\"architect\"",
        "class=\"usage-dimension-head\"",
        "usage-chart-grid",
        "usage-chart-xticks",
        "Hourly activity · ",
        "draining_alerts",
        "/api/usage/routing?task_class=",
        "id=\"usage-tokscale\"",
        "id=\"usage-tokscale-badge\"",
        "id=\"usage-tokscale-refreshed\"",
        "id=\"usage-tokscale-totals\"",
        "id=\"usage-tokscale-providers\"",
        "id=\"usage-tokscale-models-body\"",
    ] {
        assert!(
            html.contains(needle),
            "UsagePage missing upgraded telemetry/chart surface: {needle}"
        );
    }
}

#[test]
fn usage_dashboard_formats_currency_labels_tokscale_all_time_and_matches_sidebar_title() {
    let html = usage_html();
    // Title matches the sidebar link ("Costs & usage").
    assert!(
        html.contains("<h1>Costs &amp; usage</h1>"),
        "UsagePage H1 must match sidebar label 'Costs & usage'"
    );
    // Tokscale header clearly states all-time scope.
    assert!(
        html.contains("All-time"),
        "Tokscale section must clearly indicate All-time scope"
    );
    // USD formatting helper avoids raw float strings like 7.8295249999999995 USD.
    assert!(
        html.contains("formatCurrencyAmount"),
        "UsagePage script must format USD currency cleanly via formatCurrencyAmount"
    );
    // Refresh quota button refreshes the routing advisor immediately too.
    let refresh_pos = html
        .find("fetch('/api/usage/quota?refresh=network'")
        .expect("refresh fetch handler");
    let refresh_slice = &html[refresh_pos..(refresh_pos + 500).min(html.len())];
    assert!(
        refresh_slice.contains("loadRouting()"),
        "Quota refresh handler must also refresh the Routing Advisor"
    );
    // Bounded 3-pane contract remains intact.
    assert_eq!(html.matches(" usage-pane\"").count(), 3);
}

fn element_with_id(html: &str, id: &str) -> String {
    let needle = format!("id=\"{id}\"");
    let id_at = html
        .find(&needle)
        .unwrap_or_else(|| panic!("rendered page has no {needle}"));
    let start = html[..id_at].rfind('<').unwrap_or(id_at);
    let rest = &html[start..];
    let end = rest
        .find('>')
        .map(|offset| offset + 1)
        .unwrap_or(rest.len());
    rest[..end].to_string()
}

fn element_with_class(html: &str, class_name: &str) -> String {
    let needle = format!("class=\"{class_name}\"");
    let class_at = html
        .find(&needle)
        .unwrap_or_else(|| panic!("rendered page has no {needle}"));
    let start = html[..class_at].rfind('<').unwrap_or(class_at);
    let rest = &html[start..];
    let end = rest.find("</").unwrap_or(rest.len());
    rest[..end].to_string()
}

fn region_from_class<'a>(html: &'a str, class_name: &str, end_marker: &str) -> &'a str {
    let needle = format!("class=\"{class_name}\"");
    let class_at = html
        .find(&needle)
        .unwrap_or_else(|| panic!("rendered page has no {needle}"));
    let start = html[..class_at].rfind('<').unwrap_or(class_at);
    let rest = &html[start..];
    let end = rest
        .find(end_marker)
        .unwrap_or_else(|| panic!("rendered page has no {end_marker} after {needle}"));
    &rest[..end]
}

fn anchors(html: &str) -> Vec<(String, String)> {
    let mut found = Vec::new();
    let mut rest = html;
    while let Some(start) = rest.find("<a ") {
        rest = &rest[start..];
        let Some(end) = rest.find("</a>") else {
            break;
        };
        let anchor = &rest[..end];
        found.push((href_of(anchor).unwrap_or_default(), visible_text(anchor)));
        rest = &rest[end + 4..];
    }
    found
}

fn href_of(tag: &str) -> Option<String> {
    let key = "href=\"";
    let start = tag.find(key)? + key.len();
    let end = tag[start..].find('"')? + start;
    Some(tag[start..end].to_string())
}

fn visible_text(fragment: &str) -> String {
    let mut text = String::new();
    let mut in_tag = false;
    for ch in fragment.chars() {
        match ch {
            '<' => in_tag = true,
            '>' => in_tag = false,
            _ if !in_tag => text.push(ch),
            _ => {}
        }
    }
    text.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&#39;", "'")
}
