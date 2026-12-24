import { DebateStream } from "@/components/DebateStream";
import { Header } from "@/components/Header";

export default function HomePage() {
  return (
    <main className="pb-16">
      <Header date="Daily edition" topicCount={1} />
      <div className="mt-8">
        <DebateStream debateId="today" />
      </div>
    </main>
  );
}
