// Vibecrafted — Single-Focus Roster contract
// Created by Vetcoders

import Foundation

struct CockpitRoom: Identifiable, Equatable, Sendable {
  var id: String { slug }
  let slug: String               // "local" for default Local + slugs from x9bus --rooms (max 5 total)
  let title: String
  let frameSessionName: String?
  let agentCount: Int
}

struct CockpitRosterAgent: Identifiable, Equatable, Sendable {
  var id: String { "\(roomSlug):\(channel)" }
  let roomSlug: String
  let channel: Int               // 1...9
  let displayName: String
  let audience: String
  let provider: String
  let providerSessionID: String
  let leaseID: String?
  let busPath: URL?
  let frameSessionName: String?  // matched vc-frame session (or room fallback)
  let isActive: Bool
  let hasUnread: Bool
}

@MainActor
protocol CockpitRosterProviding: AnyObject {
  var rooms: [CockpitRoom] { get }
  var selectedRoomSlug: String { get }
  var agents: [CockpitRosterAgent] { get }
  var selectedAgent: CockpitRosterAgent? { get }
  var selectedFrameSessionName: String? { get }
  var frameSessions: [String] { get }
  var onFocusFrameSession: (@MainActor (String) -> Void)? { get set }
  func selectRoom(_ slug: String)
  func selectAgent(channel: Int)
  func selectAgent(id: String)
  func selectFrameSession(_ name: String)
  func refresh()
}
