// Vibecrafted — x9bus conversation
// Created by Vetcoders

import SwiftUI

struct X9BusDockView: View {
  @Bindable var model: X9BusDockModel
  var onCollapse: (() -> Void)? = nil

  var body: some View {
    VStack(spacing: 0) {
      header
      Divider()
      conversation.frame(maxWidth: .infinity, maxHeight: .infinity)
      Divider()
      composer
    }
  }

  private var header: some View {
    HStack(spacing: 8) {
      if let agent = model.activeAgent {
        Text("\(agent.channel)")
          .font(.body.monospaced().bold())
          .padding(.horizontal, 9).padding(.vertical, 4)
          .background(.quaternary, in: Capsule())
        VStack(alignment: .leading, spacing: 2) {
          Text(agent.displayName).bold()
          HStack(spacing: 5) {
            Text(agent.provider)
            if agent.roomSlug != "local" {
              Text(agent.roomSlug)
                .padding(.horizontal, 5)
                .background(.quaternary, in: Capsule())
            }
          }
          .font(.caption).foregroundStyle(.secondary)
        }
        .lineLimit(1)
      } else {
        Text("x9bus").font(.headline)
      }
      Spacer(minLength: 0)
      Button("Refresh messages", systemImage: "arrow.clockwise") { model.reloadMessages() }
        .disabled(model.activeAgent?.busPath == nil)
        .help("Refresh messages")
      Button("Hide x9bus", systemImage: "sidebar.trailing") { onCollapse?() }
        .help("Hide x9bus")
    }
    .labelStyle(.iconOnly)
    .buttonStyle(.borderless)
    .padding(12)
  }

  @ViewBuilder
  private var conversation: some View {
    if model.activeAgent == nil {
      ContentUnavailableView("Select an Agent", systemImage: "person.crop.circle")
    } else if model.messages.isEmpty {
      ContentUnavailableView("No messages yet", systemImage: "bubble.left.and.bubble.right")
    } else {
      ScrollViewReader { proxy in
        ScrollView {
          LazyVStack(spacing: 12) {
            ForEach(model.messages) { message in
              DockMessageRow(message: message).id(message.id)
            }
          }
          .padding(12)
        }
        .onChange(of: model.messages.last?.id, initial: true) { _, id in
          if let id { proxy.scrollTo(id, anchor: .bottom) }
        }
      }
    }
  }

  private var composer: some View {
    let name = model.activeAgent?.displayName ?? "agent"
    let offline = model.activeAgent.map { !$0.isActive || $0.leaseID == nil } ?? false
    let sending = model.sendState == .sending
    return VStack(alignment: .leading, spacing: 8) {
      if case .failed(let reason) = model.sendState {
        HStack(alignment: .top) {
          Label(reason, systemImage: "exclamationmark.triangle")
            .font(.caption).textSelection(.enabled)
          Spacer(minLength: 0)
          Button("Dismiss", systemImage: "xmark") { model.dismissError() }
            .labelStyle(.iconOnly).buttonStyle(.borderless)
        }
      }
      if offline {
        Text("Channel offline — no active lease").font(.caption).foregroundStyle(.secondary)
      }
      HStack(alignment: .bottom) {
        TextField("Message \(name)…", text: $model.draftText, axis: .vertical)
          .lineLimit(1...5)
          .disabled(model.activeAgent == nil)
        Button("Send", systemImage: "paperplane.fill") {
          Task { await model.sendDraft() }
        }
        .labelStyle(.iconOnly)
        .buttonStyle(.borderedProminent)
        .keyboardShortcut(.return, modifiers: .command)
        .help("Send (⌘Return)")
        .disabled(sending || model.activeAgent == nil || offline || model.draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
      }
    }
    .padding(12)
  }
}

private struct DockMessageRow: View {
  let message: X9BusDockMessage

  private var time: String {
    let value = message.timestamp
    guard let date = (try? Date(value, strategy: .iso8601))
      ?? (try? Date(value, strategy: Date.ISO8601FormatStyle(includingFractionalSeconds: true)))
    else { return String(value.prefix(16)) }
    return date.formatted(date: .omitted, time: .shortened)
  }

  var body: some View {
    let mine = message.role == .user
    VStack(alignment: mine ? .trailing : .leading, spacing: 4) {
      HStack(spacing: 6) {
        if message.role == .peer {
          Text(message.senderName)
            .padding(.horizontal, 6).padding(.vertical, 1)
            .overlay(Capsule().strokeBorder(.quaternary))
        } else {
          Text(message.senderName).bold()
        }
        Text(time).monospacedDigit().help(message.timestamp)
      }
      .lineLimit(1)
      .font(.caption)
      .foregroundStyle(.secondary)
      Text(message.text)
        .textSelection(.enabled)
        .fixedSize(horizontal: false, vertical: true)
        .padding(.horizontal, 10).padding(.vertical, 7)
        .background(
          mine ? AnyShapeStyle(Color.accentColor.opacity(0.13)) : AnyShapeStyle(.regularMaterial),
          in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
    .padding(mine ? .leading : .trailing, 20)
    .frame(maxWidth: .infinity, alignment: mine ? .trailing : .leading)
  }
}
