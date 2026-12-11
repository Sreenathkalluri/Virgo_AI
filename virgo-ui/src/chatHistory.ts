export type Message = { role: 'user' | 'assistant'; text: string; sentAt: string };

export type ConversationSummary = {
  id: string;
  hotel: string;
  date: string;
  updatedAt: string;
  title: string;
  version: number;
  additional_hotels?: string[];
};

export type Conversation = ConversationSummary & { messages: Message[] };

export type SavedChatReply = {
  conversation_id: string;
  conversation_version: number;
  saved_messages: Message[];
  routed_hotels?: string[] | null;
};
