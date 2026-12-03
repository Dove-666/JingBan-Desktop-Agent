import type { AgentArtifact, ChatMessage, ExecutionTrace } from './bridge';

export type AssistanceThread = {
  request: ChatMessage; replies: ChatMessage[]; executions: ExecutionTrace[]; files: AgentArtifact[];
};

export function assistanceThreads(messages: ChatMessage[], files: AgentArtifact[] = []) {
  const byProposal = new Map<string, AssistanceThread>();
  const requests = new Map(messages.filter(m => m.role === 'user' && (!m.source || m.source === 'user')).map(m => [m.id, m]));
  const answers = new Map<string, ChatMessage[]>();
  for (const m of messages) {
    const target = m.metadata?.reply_to;
    if (m.role === 'assistant' && (!m.source || m.source === 'assistant') && !m.screen_event && target) {
      const rows = answers.get(target) ?? [];
      rows.push(m);
      answers.set(target, rows);
    }
  }
  const members = new Set<string>(), movedFilesByReply = new Map<string, Set<string>>();
  const available = new Map(files.map(file => [file.reference, file]));
  const legacyFiles = new Map<string, Set<string>>();
  for (const file of files) {
    if (!file.message_id) continue;
    const refs = legacyFiles.get(file.message_id) ?? new Set<string>();
    refs.add(file.reference);
    legacyFiles.set(file.message_id, refs);
  }
  for (const m of messages) {
    const proposal = m.screen_event?.proposal;
    if (m.source !== 'proactive_screen' || m.screen_event?.source_kind === 'camera' ||
        !proposal?.linked_user_message_id || !['accepted_agent', 'accepted_explain'].includes(proposal.status)) continue;
    const request = requests.get(proposal.linked_user_message_id);
    if (!request || members.has(request.id)) continue;
    const replies = answers.get(request.id) ?? [];
    const executions = new Map<string, ExecutionTrace>();
    for (const row of [request, ...replies]) {
      members.add(row.id);
      const trace = row.metadata?.execution;
      if (trace) executions.set(trace.started_at || row.id, trace);
    }
    const registered = new Map<string, AgentArtifact>();
    for (const reply of replies) {
      const refs = new Set([...(reply.metadata?.artifact_refs ?? []), ...(legacyFiles.get(reply.id) ?? [])]);
      for (const ref of refs) {
        const file = available.get(ref);
        if (file) registered.set(ref, file);
      }
      movedFilesByReply.set(reply.id, refs);
    }
    byProposal.set(m.id, { request, replies, executions: [...executions.values()], files: [...registered.values()] });
  }
  return { byProposal, members, movedFilesByReply };
}
