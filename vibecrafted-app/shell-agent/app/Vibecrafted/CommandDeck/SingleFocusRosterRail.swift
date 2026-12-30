// Vibecrafted — Single-Focus Roster
// Created by Vetcoders

import SwiftUI

struct SingleFocusRosterRail: View {
  let roster: any CockpitRosterProviding

  private enum Row: Hashable {
    case room(String), agent(String), session(String)
  }

  private var selection: Binding<Row?> {
    Binding {
      roster.selectedAgent.map { Row.agent($0.id) } ?? .room(roster.selectedRoomSlug)
    } set: { row in
      switch row {
      case .room(let slug): roster.selectRoom(slug)
      case .agent(let id): roster.selectAgent(id: id)
      case .session(let name): roster.selectFrameSession(name)
      case nil: break
      }
    }
  }

  private var rooms: [CockpitRoom] {
    let rooms = roster.rooms
    return rooms.filter { $0.slug == "local" } + rooms.filter { $0.slug != "local" }
  }

  var body: some View {
    List(selection: selection) {
      Section("Rooms") {
        ForEach(rooms.prefix(5)) { room in
          HStack {
            Label(room.title, systemImage: "square.stack")
            Spacer(minLength: 0)
            if roster.selectedRoomSlug == room.slug {
              Image(systemName: "checkmark").font(.caption).accessibilityLabel("Selected room")
            }
          }
          .badge(room.agentCount)
          .tag(Row.room(room.slug))
        }
      }
      Section("Agents") {
        ForEach(roster.agents.filter { (1...9).contains($0.channel) }) { agent in
          HStack(spacing: 6) {
            Text("\(agent.channel)")
              .font(.caption.monospaced().bold())
              .frame(width: 18, height: 18)
              .background(.quaternary, in: Circle())
            Text(agent.displayName)
            Circle()
              .fill(agent.isActive ? Color.green : Color.secondary.opacity(0.35))
              .frame(width: 6, height: 6)
              .accessibilityLabel(agent.isActive ? "Active" : "Inactive")
            Spacer(minLength: 0)
            if agent.hasUnread {
              Circle().fill(Color.accentColor).frame(width: 7, height: 7)
                .accessibilityLabel("Unread")
            }
            Text("⌘\(agent.channel)").font(.caption).foregroundStyle(.secondary)
          }
          .tag(Row.agent(agent.id))
        }
      }
      if !roster.frameSessions.isEmpty {
        Section("Sessions") {
          ForEach(roster.frameSessions, id: \.self) { name in
            Label(name, systemImage: "terminal").tag(Row.session(name))
          }
        }
      }
    }
    .lineLimit(1)
    .listStyle(.sidebar)
    .safeAreaInset(edge: .bottom, alignment: .trailing) {
      Button("Refresh roster", systemImage: "arrow.clockwise") { roster.refresh() }
        .labelStyle(.iconOnly)
        .buttonStyle(.borderless)
        .help("Refresh roster")
        .padding(10)
    }
  }
}
