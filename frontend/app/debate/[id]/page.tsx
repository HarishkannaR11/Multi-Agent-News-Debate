import { DebateStream } from "@/components/DebateStream";
import { Header } from "@/components/Header";

export default function DebatePage({ params }: { params: { id: string } }) {
  return (
    <main className="pb-16">
      <Header date="Archive" topicCount={1} />
      <div className="mt-8">
        <DebateStream debateId={decodeURIComponent(params.id)} />
      </div>
    </main>
  );
}
