#![cfg(feature = "ssr")]

use axum::Router;
use axum::body::Body;
use axum::extract::DefaultBodyLimit;
use axum::http::{Request, StatusCode, header};
use leptos::config::LeptosOptions;
use tower::ServiceExt;
use vibecrafted_server_web::scaffold::api::scaffold_routes;

#[tokio::test]
async fn scaffold_actions_keep_their_body_limit_when_the_outer_router_disables_it() {
    let options = LeptosOptions::builder()
        .output_name("scaffold-action-limit-test")
        .build();
    let app: Router = scaffold_routes()
        .layer(DefaultBodyLimit::disable())
        .with_state(options);
    let limit = 2 * 1024 * 1024;
    for uri in ["/api/scaffold/status", "/api/scaffold/dispatch"] {
        for content_type in ["application/json", "application/x-www-form-urlencoded"] {
            for (size, expected) in [
                (limit, StatusCode::BAD_REQUEST),
                (limit + 1, StatusCode::PAYLOAD_TOO_LARGE),
            ] {
                let response = app
                    .clone()
                    .oneshot(
                        Request::post(uri)
                            .header(header::CONTENT_TYPE, content_type)
                            .body(Body::from(" ".repeat(size)))
                            .expect("scaffold action request"),
                    )
                    .await
                    .expect("scaffold action response");
                assert_eq!(response.status(), expected, "{uri}, {content_type}, {size}");
            }
        }
    }
}
